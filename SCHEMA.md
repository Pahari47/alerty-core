# Database schema

Generated from `alertify.db.models`. Regenerate after every schema change:

```bash
cd backend-alertify && ./venv/bin/python -m alertify.db.schema_diagram
```

An arrow is a foreign key. The label is the column on the child table.
A nullable foreign key is drawn with an open end on the parent.

## Tables

```mermaid
erDiagram
    plans ||--o{ workspaces : plan_id
    users ||--o{ password_reset_nonces : user_id
    workspaces ||--o{ workspace_members : workspace_id
    users ||--o{ workspace_members : user_id
    workspaces ||--o{ api_keys : workspace_id
    users |o--o{ api_keys : created_by_user_id
    workspaces ||--o{ projects : workspace_id
    workspaces ||--o{ monitors : workspace_id
    projects |o--o{ monitors : project_id
    workspaces ||--o{ monitor_channels : workspace_id
    monitors ||--o{ monitor_channels : monitor_id
    channels ||--o{ monitor_channels : channel_id
    workspaces ||--o{ pings : workspace_id
    monitors ||--o{ pings : monitor_id
    workspaces ||--o{ incidents : workspace_id
    monitors ||--o{ incidents : monitor_id
    workspaces ||--o{ channels : workspace_id
    workspaces ||--o{ channel_groups : workspace_id
    workspaces ||--o{ channel_group_channels : workspace_id
    channel_groups ||--o{ channel_group_channels : group_id
    channels ||--o{ channel_group_channels : channel_id
    workspaces ||--o{ monitor_channel_groups : workspace_id
    monitors ||--o{ monitor_channel_groups : monitor_id
    channel_groups ||--o{ monitor_channel_groups : group_id
    workspaces ||--o{ discord_installs : workspace_id
    workspaces ||--o{ slack_installs : workspace_id
    workspaces ||--o{ events : workspace_id
    monitors ||--o{ events : monitor_id
    workspaces ||--o{ notifications : workspace_id
    events ||--o{ notifications : event_id
    channels ||--o{ notifications : channel_id
    workspaces ||--o{ notification_attempts : workspace_id
    notifications ||--o{ notification_attempts : notification_id
    workspaces ||--o{ badges : workspace_id
    monitors |o--o{ badges : monitor_id
    projects |o--o{ badges : project_id
    workspaces ||--o{ subscriptions : workspace_id
    workspaces ||--o{ feedback : workspace_id
    users ||--o{ feedback : user_id

    plans {
        uuid id PK
        string code UK
        string name
        bool is_default
        int max_monitors
        int min_interval_seconds
        int history_retention_days
        array allowed_channels
        timestamptz created_at
        timestamptz updated_at
    }
    workspaces {
        uuid id PK
        uuid plan_id FK
        string name
        string report
        timestamptz report_enabled_at "nullable"
        string report_sent_period "nullable"
        string reminder
        timestamptz reminder_enabled_at "nullable"
        timestamptz reminder_sent_at "nullable"
        string ping_key UK "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    users {
        uuid id PK
        string email UK
        string name
        string password_hash "nullable"
        string google_sub UK "nullable"
        string picture_url "nullable"
        timestamptz email_verified_at "nullable"
        string email_otp_hash "nullable"
        timestamptz email_otp_expires_at "nullable"
        int email_otp_attempts
        int session_version
        timestamptz created_at
        timestamptz updated_at
    }
    password_reset_nonces {
        uuid id PK
        uuid user_id FK
        string nonce UK
        timestamptz expires_at
        timestamptz created_at
        timestamptz updated_at
    }
    workspace_members {
        uuid id PK
        uuid workspace_id FK
        uuid user_id FK
        string role
        timestamptz created_at
        timestamptz updated_at
    }
    api_keys {
        uuid id PK
        uuid workspace_id FK
        uuid created_by_user_id FK "nullable"
        string name
        string key_prefix
        string key_hash UK
        string access
        timestamptz last_used_at "nullable"
        timestamptz revoked_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    projects {
        uuid id PK
        uuid workspace_id FK
        string name
        timestamptz created_at
        timestamptz updated_at
    }
    monitors {
        uuid id PK
        uuid workspace_id FK
        uuid project_id FK "nullable"
        string name
        string check_type
        string status
        string schedule_type
        int interval_seconds "nullable"
        string cron_expression "nullable"
        string timezone "nullable"
        int grace_period_seconds
        array tags
        bool channels_customized
        bool only_post
        text description "nullable"
        bool keyword_filtering
        text failure_keywords
        text success_keywords
        text start_keywords
        string keyword_no_match
        string slug "nullable"
        string ping_token UK
        timestamptz next_expected_at "nullable"
        timestamptz last_ping_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    monitor_channels {
        uuid id PK
        uuid workspace_id FK
        uuid monitor_id FK
        uuid channel_id FK
        timestamptz created_at
        timestamptz updated_at
    }
    pings {
        uuid id PK
        uuid workspace_id FK
        uuid monitor_id FK
        string kind
        timestamptz received_at
        text body "nullable"
        uuid rid "nullable"
        bigint duration_ms "nullable"
        smallint exit_code "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    incidents {
        uuid id PK
        uuid workspace_id FK
        uuid monitor_id FK
        timestamptz started_at
        timestamptz resolved_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    channels {
        uuid id PK
        uuid workspace_id FK
        string name
        string type
        jsonb config
        bool enabled
        string alert_mode
        timestamptz created_at
        timestamptz updated_at
    }
    channel_groups {
        uuid id PK
        uuid workspace_id FK
        string name
        timestamptz created_at
        timestamptz updated_at
    }
    channel_group_channels {
        uuid id PK
        uuid workspace_id FK
        uuid group_id FK
        uuid channel_id FK
        timestamptz created_at
        timestamptz updated_at
    }
    monitor_channel_groups {
        uuid id PK
        uuid workspace_id FK
        uuid monitor_id FK
        uuid group_id FK
        timestamptz created_at
        timestamptz updated_at
    }
    discord_installs {
        uuid id PK
        uuid workspace_id FK
        text guild_id
        text guild_name
        timestamptz created_at
        timestamptz updated_at
    }
    slack_installs {
        uuid id PK
        uuid workspace_id FK
        text team_id
        text team_name
        text channel_id
        text channel_name
        text webhook_url
        timestamptz created_at
        timestamptz updated_at
    }
    events {
        uuid id PK
        uuid workspace_id FK
        uuid monitor_id FK
        string type
        jsonb payload
        timestamptz processed_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    notifications {
        uuid id PK
        uuid workspace_id FK
        uuid event_id FK
        uuid channel_id FK
        string status
        int attempt_count
        text last_error "nullable"
        timestamptz sent_at "nullable"
        timestamptz next_attempt_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    notification_attempts {
        uuid id PK
        uuid workspace_id FK
        uuid notification_id FK
        int attempt_number
        string status
        text error "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    badges {
        uuid id PK
        uuid workspace_id FK
        string token UK
        string kind
        uuid monitor_id FK "nullable"
        uuid project_id FK "nullable"
        string tag "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    subscriptions {
        uuid id PK
        uuid workspace_id FK UK
        text dodo_customer_id "nullable"
        text dodo_subscription_id UK "nullable"
        text dodo_product_id "nullable"
        text status "nullable"
        text interval "nullable"
        bool cancel_at_period_end
        timestamptz current_period_ends_at "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    billing_events {
        uuid id PK
        text webhook_id UK
        text event_type
        uuid workspace_id "nullable"
        timestamptz created_at
    }
    feedback {
        uuid id PK
        uuid workspace_id FK
        uuid user_id FK
        text message
        timestamptz created_at
        timestamptz updated_at
    }
```

## Indexes

| Table | Name | Columns | Notes |
|---|---|---|---|
| plans | `pk_plans` | id | primary key |
| plans | `uq_plans_code` | code | unique |
| plans | `uq_plans_one_default` | is_default | unique, partial: is_default |
| workspaces | `pk_workspaces` | id | primary key |
| workspaces | `uq_workspaces_ping_key` | ping_key | unique |
| workspaces | `ix_workspaces_plan_id` | plan_id |  |
| users | `pk_users` | id | primary key |
| users | `uq_users_email` | email | unique |
| users | `uq_users_google_sub` | google_sub | unique |
| password_reset_nonces | `pk_password_reset_nonces` | id | primary key |
| password_reset_nonces | `uq_password_reset_nonces_nonce` | nonce | unique |
| password_reset_nonces | `ix_password_reset_nonces_expires_at` | expires_at |  |
| password_reset_nonces | `ix_password_reset_nonces_user_id` | user_id |  |
| workspace_members | `pk_workspace_members` | id | primary key |
| workspace_members | `uq_workspace_members_workspace_id_user_id` | workspace_id, user_id | unique |
| workspace_members | `ix_workspace_members_user_id` | user_id |  |
| api_keys | `pk_api_keys` | id | primary key |
| api_keys | `uq_api_keys_key_hash` | key_hash | unique |
| api_keys | `ix_api_keys_created_by_user_id` | created_by_user_id |  |
| api_keys | `ix_api_keys_workspace_id` | workspace_id |  |
| projects | `pk_projects` | id | primary key |
| projects | `ix_projects_workspace_id` | workspace_id |  |
| monitors | `pk_monitors` | id | primary key |
| monitors | `uq_monitors_ping_token` | ping_token | unique |
| monitors | `ix_monitors_due` | next_expected_at | partial: status IN ('new', 'up') |
| monitors | `ix_monitors_project_id` | project_id |  |
| monitors | `ix_monitors_workspace_id` | workspace_id |  |
| monitors | `uq_monitors_workspace_id_slug` | workspace_id, slug | unique, partial: slug IS NOT NULL |
| monitor_channels | `pk_monitor_channels` | id | primary key |
| monitor_channels | `uq_monitor_channels_monitor_id_channel_id` | monitor_id, channel_id | unique |
| monitor_channels | `ix_monitor_channels_channel_id` | channel_id |  |
| monitor_channels | `ix_monitor_channels_workspace_id` | workspace_id |  |
| pings | `pk_pings` | id | primary key |
| pings | `ix_pings_monitor_id_received_at` | monitor_id, received_at |  |
| pings | `ix_pings_monitor_id_rid_received_at` | monitor_id, rid, received_at |  |
| pings | `ix_pings_workspace_id` | workspace_id |  |
| incidents | `pk_incidents` | id | primary key |
| incidents | `ix_incidents_monitor_id` | monitor_id |  |
| incidents | `ix_incidents_workspace_id` | workspace_id |  |
| incidents | `uq_incidents_one_open` | monitor_id | unique, partial: resolved_at IS NULL |
| channels | `pk_channels` | id | primary key |
| channels | `ix_channels_workspace_id` | workspace_id |  |
| channel_groups | `pk_channel_groups` | id | primary key |
| channel_groups | `uq_channel_groups_workspace_id_name` | workspace_id, name | unique |
| channel_groups | `ix_channel_groups_workspace_id` | workspace_id |  |
| channel_group_channels | `pk_channel_group_channels` | id | primary key |
| channel_group_channels | `uq_channel_group_channels_group_id_channel_id` | group_id, channel_id | unique |
| channel_group_channels | `ix_channel_group_channels_channel_id` | channel_id |  |
| channel_group_channels | `ix_channel_group_channels_workspace_id` | workspace_id |  |
| monitor_channel_groups | `pk_monitor_channel_groups` | id | primary key |
| monitor_channel_groups | `uq_monitor_channel_groups_monitor_id_group_id` | monitor_id, group_id | unique |
| monitor_channel_groups | `ix_monitor_channel_groups_group_id` | group_id |  |
| monitor_channel_groups | `ix_monitor_channel_groups_workspace_id` | workspace_id |  |
| discord_installs | `pk_discord_installs` | id | primary key |
| discord_installs | `uq_discord_installs_workspace_id_guild_id` | workspace_id, guild_id | unique |
| discord_installs | `ix_discord_installs_workspace_id` | workspace_id |  |
| slack_installs | `pk_slack_installs` | id | primary key |
| slack_installs | `uq_slack_installs_workspace_id_team_id_channel_id` | workspace_id, team_id, channel_id | unique |
| slack_installs | `ix_slack_installs_workspace_id` | workspace_id |  |
| events | `pk_events` | id | primary key |
| events | `ix_events_monitor_id` | monitor_id |  |
| events | `ix_events_unprocessed` | created_at | partial: processed_at IS NULL |
| events | `ix_events_workspace_id` | workspace_id |  |
| notifications | `pk_notifications` | id | primary key |
| notifications | `uq_notifications_event_id_channel_id` | event_id, channel_id | unique |
| notifications | `ix_notifications_channel_id` | channel_id |  |
| notifications | `ix_notifications_due` | next_attempt_at | partial: status = 'pending' |
| notifications | `ix_notifications_workspace_id` | workspace_id |  |
| notification_attempts | `pk_notification_attempts` | id | primary key |
| notification_attempts | `uq_notification_attempts_notification_id_attempt_number` | notification_id, attempt_number | unique |
| notification_attempts | `ix_notification_attempts_notification_id` | notification_id |  |
| notification_attempts | `ix_notification_attempts_workspace_id` | workspace_id |  |
| badges | `pk_badges` | id | primary key |
| badges | `uq_badges_token` | token | unique |
| badges | `ix_badges_workspace_id` | workspace_id |  |
| badges | `uq_badges_monitor_id` | monitor_id | unique, partial: monitor_id IS NOT NULL |
| badges | `uq_badges_project_id` | project_id | unique, partial: project_id IS NOT NULL |
| badges | `uq_badges_workspace_id_tag` | workspace_id, tag | unique, partial: tag IS NOT NULL |
| subscriptions | `pk_subscriptions` | id | primary key |
| subscriptions | `uq_subscriptions_dodo_subscription_id` | dodo_subscription_id | unique |
| subscriptions | `uq_subscriptions_workspace_id` | workspace_id | unique |
| billing_events | `pk_billing_events` | id | primary key |
| billing_events | `uq_billing_events_webhook_id` | webhook_id | unique |
| feedback | `pk_feedback` | id | primary key |
| feedback | `ix_feedback_user_id` | user_id |  |
| feedback | `ix_feedback_workspace_id` | workspace_id |  |
| feedback | `ix_feedback_workspace_id_created_at` | workspace_id, created_at |  |
