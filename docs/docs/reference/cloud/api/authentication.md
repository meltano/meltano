---
title: Authentication
description: Get an access token for the Meltano Cloud REST API with an API client's ID and secret.
sidebar_position: 0
---

Every request to the Meltano Cloud API needs an access token in the `Authorization` header. A script, app or other service gets one with an API client's ID and secret.

To try the API by hand, you can copy a short-lived **Developer Token** from [your personal settings](/meltano-cloud/personal-settings#api-keys) instead.

---

## Get an access token

The examples use `https://cloud.example.com`. Replace it with the address where you use Meltano Cloud.

### 1. Create an API client

In your personal settings, go to [**API Keys**](/meltano-cloud/personal-settings#api-keys) and click **New API Client**. Copy the client ID and secret. The secret is shown only once.

The API client has the same access as your user.

### 2. Find where to request a token

Each Meltano Cloud deployment publishes how to authenticate with its API. You do not need a token to read this:

```bash
curl https://cloud.example.com/.well-known/oauth-protected-resource/api
```

```json
{
  "resource": "https://cloud.example.com/api",
  "authorization_servers": ["<LOGIN_SERVER_URL>/"],
  "bearer_methods_supported": ["header"],
  "resource_name": "Meltano Cloud API",
  "meltano_cli_client_id": "..."
}
```

Field | Description
----- | -----------
`resource` | The address of the API, which is also the `audience` to request a token for
`authorization_servers` | The login server that issues tokens
`meltano_cli_client_id` | Used by the [Meltano CLI](/reference/command-line-interface#cloud) to log in with a browser. An API client does not need it

The login server is different for each deployment. In the commands below, replace `<LOGIN_SERVER_URL>` with the address in `authorization_servers`, without the `/` at the end.

The login server publishes its `token_endpoint`:

```bash
curl "<LOGIN_SERVER_URL>/.well-known/openid-configuration"
```

### 3. Request a token

Send the client ID and secret to the `token_endpoint`, with the `resource` from step 2 as the `audience`:

```bash
curl "<LOGIN_SERVER_URL>/oauth/token" \
  --data grant_type=client_credentials \
  --data client_id="$CLIENT_ID" \
  --data-urlencode client_secret="$CLIENT_SECRET" \
  --data audience=https://cloud.example.com/api
```

The response has the `access_token`, and `expires_in` gives its lifetime in seconds. Use the same token until it expires, then request another.

### 4. Call the API

```bash
curl https://cloud.example.com/api/workspaces \
  --header "Authorization: Bearer $ACCESS_TOKEN"
```

---

## Troubleshooting

Problem | What to do
------- | ----------
The token request fails with `401` | Check the client ID and secret, and that the API client has not been deleted
The token request fails with `403` | Check that `audience` is exactly the `resource` from step 2. If it is, the API client may be older than that address: create a new one
The API responds with `401` | The token has expired, or was requested for another deployment. Request a new one

Keep client secrets private, and never commit them to version control.
