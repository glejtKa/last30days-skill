# Deploying last30days to Streamlit in Snowflake

## Prerequisites

- Snowflake account with ACCOUNTADMIN (or a role with CREATE INTEGRATION privileges)
- OpenAI API key and/or xAI API key

## Step 1: Create Secrets

Store your API keys as Snowflake Secrets so the app can read them at runtime.

```sql
-- Use a database/schema for your secrets
USE DATABASE my_db;
USE SCHEMA my_schema;

CREATE OR REPLACE SECRET openai_api_key
  TYPE = GENERIC_STRING
  SECRET_STRING = 'sk-your-openai-key-here';

CREATE OR REPLACE SECRET xai_api_key
  TYPE = GENERIC_STRING
  SECRET_STRING = 'xai-your-xai-key-here';
```

## Step 2: Create Network Rules

These allow outbound HTTPS to the required APIs.

```sql
CREATE OR REPLACE NETWORK RULE openai_rule
  MODE = EGRESS
  TYPE = HOST_PORT
  VALUE_LIST = ('api.openai.com:443');

CREATE OR REPLACE NETWORK RULE xai_rule
  MODE = EGRESS
  TYPE = HOST_PORT
  VALUE_LIST = ('api.x.ai:443');

CREATE OR REPLACE NETWORK RULE reddit_rule
  MODE = EGRESS
  TYPE = HOST_PORT
  VALUE_LIST = ('www.reddit.com:443');
```

## Step 3: Create External Access Integration

```sql
CREATE OR REPLACE EXTERNAL ACCESS INTEGRATION last30days_access
  ALLOWED_NETWORK_RULES = (openai_rule, xai_rule, reddit_rule)
  ALLOWED_AUTHENTICATION_SECRETS = (openai_api_key, xai_api_key)
  ENABLED = TRUE;
```

## Step 4: Create the Streamlit App

In Snowsight:

1. Go to **Streamlit** in the left nav
2. Click **+ Streamlit App**
3. Name it `last30days`
4. Select your warehouse and database/schema
5. Paste the contents of `streamlit_app.py` into the editor
6. In the app settings, configure:
   - **External access integrations:** `LAST30DAYS_ACCESS`
   - **Secrets:** `openai_api_key`, `xai_api_key`

Or via SQL:

```sql
CREATE OR REPLACE STREAMLIT my_db.my_schema.last30days
  ROOT_LOCATION = '@my_db.my_schema.my_stage/last30days'
  MAIN_FILE = 'streamlit_app.py'
  QUERY_WAREHOUSE = 'MY_WAREHOUSE'
  EXTERNAL_ACCESS_INTEGRATIONS = (LAST30DAYS_ACCESS)
  SECRETS = ('openai_api_key' = my_db.my_schema.openai_api_key,
             'xai_api_key' = my_db.my_schema.xai_api_key);
```

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `HTTP 403` from OpenAI/xAI | External Access Integration not attached | Attach `LAST30DAYS_ACCESS` to the Streamlit app |
| `_snowflake module not found` | Running outside Snowflake | This file is for Snowflake only; use `scripts/last30days.py` locally |
| `Secret not found` | Secrets not linked to app | Add secrets in app settings or the `SECRETS` clause |
| `Connection timed out` | Network rule missing | Verify all three network rules exist and are in the integration |
| `HTTP 401 Unauthorized` | Bad API key in secret | Recreate the secret with the correct key |
