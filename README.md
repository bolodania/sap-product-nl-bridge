# SAP Product Master NL Bridge

A Flask service that accepts **natural language questions** about SAP S/4HANA
product master data, uses **SAP AI Core (Claude)** to determine which API to
call, executes the call with **PrincipalPropagation** (real user identity), and
returns a **natural language answer**.

Registered as a **Joule Skill** — Joule passes the logged-in user's JWT in the
`Authorization: Bearer` header, which is forwarded to S/4HANA via the Cloud
Connector, so audit logs show the real user identity.

---

## Architecture

```
User (Joule chat)
  │  "What is the base unit of product TG11?"
  ▼
Joule Agent Builder  (Skill call)
  │  POST /ask  {"question": "..."}
  │  Authorization: Bearer <user-JWT>   ← Joule sends this for Skills ✅
  ▼
NL Bridge  (this service, CF app)
  │
  ├─ Step 1: Call AI Core (Claude) with tool schema + question
  │          → LLM returns: {"tool": "get_product", "args": {"product": "TG11"}}
  │
  ├─ Step 2: Execute tool against S/4HANA
  │          → sap_destination.py forwards user JWT as X-user-token
  │          → Destination service performs token exchange
  │          → Proxy-Authorization sent to CF Connectivity proxy
  │          → Cloud Connector → S/4HANA (real user identity ✅)
  │
  └─ Step 3: Call AI Core (Claude) with S/4HANA data + question
             → LLM returns: "The base unit of TG11 is KG (Kilogram)."
  ▼
Joule displays the answer to the user
```

---

## Why this approach instead of MCP?

| | MCP server | NL Bridge (this service) |
|---|---|---|
| PrincipalPropagation | ❌ Joule restriction | ✅ Works (Joule passes JWT to Skills) |
| Natural language I/O | Joule's LLM handles it | ✅ Your LLM (AI Core) handles it |
| Control over answers | ❌ Joule formats them | ✅ You control the prompt |
| JWT validation | Not possible | ✅ XSUAA validates incoming JWT |

---

## Project Structure

```
nl_bridge/
├── app.py                  # Flask app — POST /ask endpoint
├── sap_destination.py      # BTP Destination service client (shared with mcp_server)
├── tool_executor.py        # S/4HANA OData tool dispatcher (shared with mcp_server)
├── tools.py                # Tool definitions (shared with mcp_server)
├── tool_schema_prompt.py   # Generates LLM system prompt from tool definitions
├── xsuaa-config.json       # XSUAA service configuration (used with cf create-service)
├── manifest.yml            # CF deployment manifest
├── requirements.txt        # Python dependencies
├── .env.example            # Environment variable template
└── README.md               # This file
```

---

## API

### `POST /ask`

**Request:**
```json
{"question": "What is the base unit of product TG11?"}
```

**Response:**
```json
{"answer": "The base unit of product TG11 is KG (Kilogram)."}
```

**Headers (when called by Joule):**
```
Authorization: Bearer <user-JWT>
Content-Type: application/json
```

### `GET /health`

```json
{
  "status": "ok",
  "service": "sap-product-nl-bridge",
  "version": "1.0.0",
  "model": "anthropic--claude-4.5-sonnet"
}
```

---

## BTP Setup

### 1. Create service instances

```bash
# Destination service
cf create-service destination lite Hackathon-destination

# Connectivity service (required for PrincipalPropagation via Cloud Connector)
cf create-service connectivity lite Hackathon-connectivity

# XSUAA service (required for JWT validation of incoming Joule requests)
# Uses xsuaa-config.json in this directory
cf create-service xsuaa application Hackathon-xsuaa -c xsuaa-config.json
```

> **AI Core** — see [Section 2](#2-ai-core-credentials) below. No `cf create-service` needed if using flat env vars.

### 2. AI Core credentials

AI Core credentials are resolved in this priority order:

#### Option A — Flat env vars (recommended when AI Core is in a different subaccount)

Get credentials from: **BTP Cockpit → AI Core instance → Service Keys → Create key → View credentials**

```bash
cf set-env sap-product-nl-bridge AICORE_BASE_URL      "https://<ai-api-url>/v2"
cf set-env sap-product-nl-bridge AICORE_AUTH_URL      "https://<subdomain>.authentication.<region>.hana.ondemand.com/oauth/token"
cf set-env sap-product-nl-bridge AICORE_CLIENT_ID     "sb-..."
cf set-env sap-product-nl-bridge AICORE_CLIENT_SECRET "..."
cf set-env sap-product-nl-bridge AICORE_RESOURCE_GROUP "default"
cf restage sap-product-nl-bridge
```

Leave `# - default_aicore` commented out in `manifest.yml`.

#### Option B — CF service binding (when AI Core is in the same subaccount)

Uncomment `- default_aicore` in `manifest.yml` services list, then `cf push`.

### 3. Create the S/4HANA destination in BTP Cockpit

| Field | Value |
|---|---|
| Name | `S4HANA_PRODUCT_SRV` |
| Type | HTTP |
| URL | `http://<s4hana-host>:<port>` (internal hostname via Cloud Connector) |
| Authentication | `PrincipalPropagation` |
| Proxy Type | `OnPremise` |

### 4. Configure Cloud Connector principal propagation

In the Cloud Connector admin UI:
1. **Cloud To On-Premise** → **Principal Propagation**
2. Map the XSUAA/IAS user identity to S/4HANA users
3. Ensure the system mapping for your S/4HANA host allows PP

### 5. Create the Joule Skill destination

First, get the XSUAA service key:
```bash
cf create-service-key Hackathon-xsuaa nl-bridge-key
cf service-key Hackathon-xsuaa nl-bridge-key
```

In BTP Cockpit → Connectivity → Destinations, create a destination for Joule → NL Bridge:

| Field | Value |
|---|---|
| Name | `NL-Bridge-Product` |
| Type | HTTP |
| URL | `https://sap-product-nl-bridge-<random>.cfapps.<region>.hana.ondemand.com` |
| Authentication | `OAuth2UserTokenExchange` |
| Client ID | `clientid` from the service key |
| Client Secret | `clientsecret` from the service key |
| Token Service URL | `url` from the service key + `/oauth/token` |

### 6. Register as a Joule Skill

In Joule Agent Builder:
- **Destination**: `NL-Bridge-Product`
- **Path**: `/ask`
- **Method**: POST
- **Input schema**: `{"question": "<user question>"}`
- **Output**: `{"answer": "<natural language answer>"}`

---

## Deploy

```bash
cf push
```

After deployment, get the URL:
```bash
cf app sap-product-nl-bridge
```

---

## Local Development

### 1. Copy env template

```bash
cp .env.example .env
# Edit .env: fill in AICORE_* vars and S4_BASE_URL / S4_USERNAME / S4_PASSWORD
```

### 2. AI Core credentials (local)

Either set the `AICORE_*` vars in `.env`, or create `env_config.json` (not committed to git):

```json
{
  "AICORE_BASE_URL": "https://<ai-core-api-url>/v2",
  "AICORE_AUTH_URL": "https://<subdomain>.authentication.<region>.hana.ondemand.com/oauth/token",
  "AICORE_CLIENT_ID": "...",
  "AICORE_CLIENT_SECRET": "...",
  "AICORE_RESOURCE_GROUP": "default"
}
```

### 3. Run

```bash
pip install -r requirements.txt
python app.py
```

### 4. Test

```bash
# Health check
curl http://localhost:5002/health

# Ask a question (no auth needed locally)
curl -s -X POST http://localhost:5002/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the base unit of product TG11?"}' | jq .

# Ask about plant data
curl -s -X POST http://localhost:5002/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "Which plants is product TG11 assigned to?"}' | jq .

# Ask with filter
curl -s -X POST http://localhost:5002/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "List the first 5 finished goods products"}' | jq .
```

---

## How the LLM selects tools

At startup, `tool_schema_prompt.py` generates a system prompt from the 62 tool
definitions in `tools.py`. The prompt describes each tool's name, purpose, and
parameters. The LLM (Claude) reads this prompt and returns a JSON object:

```json
{"tool": "get_product", "args": {"product": "TG11", "select": "Product,BaseUnit,ProductType"}}
```

The NL Bridge executes this tool call against S/4HANA, then asks the LLM to
generate a natural language answer from the returned data.

If the question cannot be answered with the available tools, the LLM returns:
```json
{"tool": null, "reason": "This question is not about product master data."}
```

---

## XSUAA Configuration (`xsuaa-config.json`)

The `xsuaa-config.json` file defines the XSUAA application security descriptor:

- **`xsappname`**: `sap-product-nl-bridge` — unique identifier for this app's XSUAA instance
- **Scope**: `sap-product-nl-bridge.user` — must be granted to users/groups allowed to call `/ask`
- **Role template**: `NLBridgeUser` — assign in BTP Cockpit → Security → Role Collections

After creating the XSUAA service and deploying the app, assign the `NLBridgeUser` role
collection to the users or groups that should have access via Joule.