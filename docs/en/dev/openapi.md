---
outline: deep
---

# AstrBot HTTP API

Starting from v4.18.0, AstrBot provides API Key based HTTP APIs for programmatic access.

## Quick Start

1. Open `Settings → OpenAPI` in the WebUI and click `Create API Key`.
2. Include the API key in request headers:

```http
Authorization: Bearer abk_xxx
```

Also supported:

```http
X-API-Key: abk_xxx
```

3. For chat endpoints, `username` is required:

- `POST /api/v1/chat`: request body must include `username`
- `GET /api/v1/chat/sessions`: query params must include `username`

The local OpenAPI schema is available at `http://localhost:6185/api/v1/openapi.json`, and the interactive docs are available at `http://localhost:6185/api/v1/docs`.

## Scope Permissions

API Keys can be configured with `scopes`. See the [API Scope–Endpoint Reference](./openapi-scopes.md) for each scope's purpose, inheritance rules, and complete endpoint list.

If the API Key does not include the required scope for the target endpoint, the request will return `403 Insufficient API key scope`.

- `config` is not selected by default in the WebUI and automatically includes `bot` and `provider`.
- `config:edit_admin` and `chat:admin` must be granted explicitly and are never inherited from their parent scopes.
- Deselecting `bot` or `provider` in the WebUI also removes the dependent `config` scope.

Developer API keys currently support 11 top-level scopes and two sensitive sub-scopes. `tool`, `skills`, `kb`, and `system` are not valid developer API key scopes. Use the singular `skill` scope for `/api/v1/skills/*` endpoints.

Every operation in the interactive reference also displays `Required scope: ...`; operations involving administrator capabilities additionally display `Conditional sensitive scope: ...`.

## Common Endpoints

**Chat**

Interact with AstrBot's built-in Agent. Supports plugin calls, tool calls, and other capabilities — consistent with IM-side chat.

- `POST /api/v1/chat`: send chat message (SSE stream, server generates UUID when `session_id` is omitted)
- `GET /api/v1/chat/sessions`: list sessions for a specific `username` with pagination
- `GET /api/v1/chat/configs`: list available config files for chat (use `GET /api/v1/config-profiles` to manage full config profiles)
- `POST /api/v1/file`: upload an attachment for later use in message segments

**Bots and Providers**

- `GET /api/v1/bots`: list bot/platform configurations
- `POST /api/v1/bots`: create a bot/platform configuration
- `GET /api/v1/providers`: list model provider configurations
- `GET /api/v1/provider-sources`: list provider source configurations

**Personas, Plugins, MCP, and Skills**

- `GET /api/v1/personas`: list personas
- `GET /api/v1/plugins`: list plugins
- `GET /api/v1/mcp/servers`: list MCP servers
- `GET /api/v1/skills`: list skills

**Proactive IM Messages**

- `POST /api/v1/im/messages`: send a proactive message via UMO
- `GET /api/v1/im/bots`: list bot/platform IDs

## `message` Field Format (Important)

The `message` field in `POST /api/v1/chat` and `POST /api/v1/im/messages` supports two formats:

1. String: plain text message
2. Array: message segments (message chain)

### 1. Plain Text Format

```json
{
  "message": "Hello"
}
```

### 2. Message Segment Array Format

```json
{
  "message": [
    { "type": "plain", "text": "Please see this file" },
    { "type": "file", "attachment_id": "9a2f8c72-e7af-4c0e-b352-111111111111" }
  ]
}
```

Supported `type` values:

| type | Required Fields | Optional Fields | Description |
| --- | --- | --- | --- |
| `plain` | `text` | - | Text segment |
| `reply` | `message_id` | `selected_text` | Quote-reply a message |
| `image` | `attachment_id` | - | Image attachment segment |
| `record` | `attachment_id` | - | Audio attachment segment |
| `file` | `attachment_id` | - | Generic file segment |
| `video` | `attachment_id` | - | Video attachment segment |

* The `reply` segment is currently only supported for `/api/v1/chat`, not for `POST /api/v1/im/messages`.

Notes:

- `attachment_id` comes from an existing attachment record, or from `POST /api/v1/file` after uploading an attachment with the `file` scope.
- `reply` cannot be the only segment; at least one content segment (e.g. `plain/image/file/...`) is required.
- A request with only `reply` or empty content will return an error.

### `message` Usage in Chat API

`POST /api/v1/chat` additionally requires `username`, with optional `session_id` (a UUID is auto-generated if omitted).

`username` is a caller-declared WebChat identity used as the message sender and session owner. A key with only `chat` is rejected when the value matches any configured administrator ID and is prevented from receiving an administrator role inside the message pipeline. The sensitive `chat:admin` sub-scope explicitly permits configured administrator IDs; it does not make arbitrary usernames administrators. Integrations should still map external users to stable, application-controlled usernames.

```json
{
  "username": "alice",
  "session_id": "my_session_001",
  "message": [
    { "type": "plain", "text": "Please summarize this PDF" },
    { "type": "file", "attachment_id": "9a2f8c72-e7af-4c0e-b352-111111111111" }
  ],
  "enable_streaming": true
}
```

### `message` Usage in IM Message API

`POST /api/v1/im/messages` requires `umo` + `message`.

```json
{
  "umo": "webchat:FriendMessage:openapi_probe",
  "message": [
    { "type": "plain", "text": "This is a proactive message" },
    { "type": "image", "attachment_id": "9a2f8c72-e7af-4c0e-b352-222222222222" }
  ]
}
```

### Rich Segments in IM Message API

`POST /api/v1/im/messages` also accepts the segments below. `POST /api/v1/chat` does not.

| type | Required Fields | Optional Fields | Platforms |
| --- | --- | --- | --- |
| `at` | `user_id` | `name` | OneBot v11, QQ Official, Discord, KOOK, Lark, LINE, Mattermost, Misskey, Satori, Slack, Telegram, WeCom AI Bot |
| `at_all` | - | - | OneBot v11, QQ Official, Discord, KOOK, Lark, Mattermost |
| `actionrow` | `buttons` | `fallback_text`, `action_timeout` | All; some platforms show text instead of buttons |
| `json` | `data` | - | OneBot v11, KOOK, WebChat |
| `node` | `user_id`, `content` | `name` | OneBot v11, Satori |
| `nodes` | `nodes` | - | OneBot v11, Satori |
| `face` | `id` | - | OneBot v11 |
| `poke` | `id` | `poke_type` | OneBot v11 |
| `share` | `url`, `title` | `content`, `image` | OneBot v11 |
| `location` | `lat`, `lon` | `title`, `content` | OneBot v11 |
| `music` | `music_type`, plus `id` or, for `custom`, `url`, `audio`, and `title` | `content`, `image` | OneBot v11 |
| `contact` | `contact_type` (`qq` or `group`), `id` | - | OneBot v11 |
| `rps`, `dice`, `shake` | - | - | OneBot v11 |

Notes:

- If a built-in platform cannot send a segment, the request fails with an error and nothing is sent. Segments for platform adapters installed as plugins are not checked.
- For Telegram, put the username without `@` in the `name` field of `at`.
- The `content` of a `node` accepts `plain`, `image`, `record`, `video`, `file`, `at`, `face`, and `json`.
- `text` and `audio` are aliases of `plain` and `record`.

```json
{
  "umo": "my_bot:GroupMessage:123456",
  "message": [
    { "type": "at", "user_id": "10001" },
    { "type": "plain", "text": "Build failed" },
    {
      "type": "actionrow",
      "buttons": [
        {
          "id": "log",
          "label": "Open log",
          "action": { "type": "url", "url": "https://ci.example.com/1" }
        }
      ]
    }
  ]
}
```

To send a merged forward message:

```json
{
  "umo": "my_bot:GroupMessage:123456",
  "message": [
    {
      "type": "nodes",
      "nodes": [
        {
          "user_id": "10001",
          "name": "CI",
          "content": [{ "type": "plain", "text": "Step 1 passed" }]
        },
        {
          "user_id": "10001",
          "name": "CI",
          "content": [{ "type": "plain", "text": "Step 2 failed" }]
        }
      ]
    }
  ]
}
```

## Example

```bash
curl -N 'http://localhost:6185/api/v1/chat' \
  -H 'Authorization: Bearer abk_xxx' \
  -H 'Content-Type: application/json' \
  -d '{"message":"Hello","username":"alice"}'
```

## Full API Reference

Use the interactive docs:

- https://docs.astrbot.app/scalar.html
