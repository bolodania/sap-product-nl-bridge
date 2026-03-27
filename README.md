# SAP Product Master NL Bridge

A Flask service that accepts **natural language questions** about SAP S/4HANA
product master data, uses **SAP AI Core (Claude)** to determine which OData API
to call, executes the call via the **BTP Destination service**, and returns a
**natural language answer**.

Registered as a **Joule Skill** — Joule passes the logged-in user's JWT in the
`Authorization: Bearer` header. The service supports any destination authentication
type (BasicAuthentication, OAuth2, PrincipalPropagation), making it usable with
both on-premise and cloud S/4HANA systems.

---

## Architecture

```
User (Joule chat)
  │  "What is the base unit of product TG11?"
  ▼
Joule Studio  (Skill call)
  │  POST /ask  {"question": "..."}
  │  Authorization: Bearer <user-JWT>
  ▼
NL Bridge  (this service, CF app)
  │
  ├─ Step 1: Call AI Core (Claude) with tool schema + question
  │          → LLM returns: {"tool": "get_product", "args": {"product": "TG11"}}
  │
  ├─ Step 2: Execute tool against S/4HANA via BTP Destination service
  │          → Destination handles auth (BasicAuth / OAuth2 / PrincipalPropagation)
  │          → For PP: user JWT forwarded as X-user-token for token exchange,
  │            request routed via CF Connectivity proxy → Cloud Connector → S/4HANA
  │
  └─ Step 3: Call AI Core (Claude) with S/4HANA data + question
             → LLM returns: "The base unit of TG11 is KG (Kilogram)."
  ▼
Joule displays the answer to the user
```

## How the LLM selects tools

The 62 tools defined in `tools.py` cover **read-only** OData GET endpoints of
`API_PRODUCT_SRV` — product headers, descriptions, plant data, units of measure,
sales data, purchasing data, etc. Write operations (POST/PATCH) are not supported.

At startup, `tool_schema_prompt.py` generates a system prompt from these tool
definitions. The prompt describes each tool's name, purpose, and parameters.
The LLM (Claude) reads this prompt and returns a JSON object:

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

## Why this approach instead of MCP?

| | MCP server | NL Bridge (this service) |
|---|---|---|
| PrincipalPropagation | ❌ Joule AI Agent restriction | ✅ Works — Joule passes user JWT to Actions |
| NL understanding (intent / skill routing) | ✅ Joule's LLM | ✅ Joule's LLM (unchanged) |
| Data retrieval & answer generation | Joule's LLM calls MCP tools | ✅ Dedicated AI Core LLM call |
| Final answer formatting | ✅ Joule formats it | Configurable — Joule can format, or the service returns the final text |
| S/4HANA query logic | Determined by Joule's LLM | Implemented in the service (tool selection + OData mapping) |
| JWT validation of incoming requests | ❌ Not possible with MCP | ✅ XSUAA validates the incoming JWT |

> **Note:** Joule still handles natural language understanding at the agent level — it classifies the user's intent and decides which Skill/Agent to invoke. The NL Bridge takes over from there: it uses its own LLM (AI Core) to translate the question into an S/4HANA OData call and generate the answer. Whether Joule or the NL Bridge formats the final response shown to the user is a configuration choice in Joule Studio.

---

## Project Structure

```
nl_bridge/
├── app.py                  # Flask app — POST /ask endpoint
├── sap_destination.py      # BTP Destination service client
├── tool_executor.py        # S/4HANA OData tool dispatcher
├── tools.py                # Tool definitions (62 OData tools for API_PRODUCT_SRV)
├── tool_schema_prompt.py   # Generates LLM system prompt from tool definitions
├── openapi.json            # OpenAPI 3.0.3 specification — upload this when creating a Joule Action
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

> **AI Core** — the `default_aicore` service instance must exist before `cf push`. See [Section 2](#2-ai-core-credentials) if using flat env vars instead.

### 2. AI Core credentials

AI Core credentials are resolved in this priority order:

#### Option A — CF service binding *(default — AI Core in the same subaccount)*

`manifest.yml` already includes `- default_aicore` in the services list. Create the service instance if it doesn't exist yet, then `cf push`.

#### Option B — Flat env vars (AI Core in a different subaccount)

Comment out `- default_aicore` in `manifest.yml`, then set the credentials via env vars:

Get credentials from: **BTP Cockpit → AI Core instance → Service Keys → Create key → View credentials**

```bash
cf set-env sap-product-nl-bridge AICORE_BASE_URL \
  'https://<ai-api-url>/v2'
cf set-env sap-product-nl-bridge AICORE_AUTH_URL \
  'https://<subdomain>.authentication.<region>.hana.ondemand.com/oauth/token'
cf set-env sap-product-nl-bridge AICORE_CLIENT_ID \
  'sb-...'
cf set-env sap-product-nl-bridge AICORE_CLIENT_SECRET \
  '<secret>'
cf set-env sap-product-nl-bridge AICORE_RESOURCE_GROUP 'default'
cf restage sap-product-nl-bridge
```

> **Tip:** Use single quotes around values that contain special characters (`!`, `$`, `|`, `=`). Double quotes cause the shell to interpret `$` and `!`, which can silently corrupt the value.

### 3. Create the S/4HANA destination in BTP Cockpit

The service works with any authentication type supported by the BTP Destination service. The destination name must match the `DESTINATION_NAME` env var in `manifest.yml` (default: `S4HANA_PRODUCT_SRV`).

| Auth type | Typical use case | Proxy Type |
|---|---|---|
| `PrincipalPropagation` | On-premise S/4HANA, real user identity forwarded | `OnPremise` |
| `BasicAuthentication` | On-premise S/4HANA, technical user | `OnPremise` |
| `OAuth2ClientCredentials` | Cloud S/4HANA, technical user | `Internet` |
| `OAuth2SAMLBearerAssertion` | Cloud S/4HANA, user identity forwarded | `Internet` |

**URL:** `http://<virtual-host>:<virtual-port>` for on-premise and Private Edition (virtual host from CC → Cloud To On-Premise mapping); `https://<tenant>.s4hana.ondemand.com` for S/4HANA Cloud public.

### 4. Configure Cloud Connector principal propagation *(optional — only for PrincipalPropagation destinations)*

In the Cloud Connector admin UI:
1. **Cloud To On-Premise** → **Principal Propagation**
2. Map the XSUAA/IAS user identity to S/4HANA users
3. Ensure the system mapping for your S/4HANA host allows PP

### 5. Deploy

```bash
cf push
cf app sap-product-nl-bridge | grep routes
```

Note the route (e.g. `sap-product-nl-bridge-xxxx.cfapps.eu10.hana.ondemand.com`) — you'll need it in the next step.

### 6. Create the Joule Skill destination

Get the XSUAA service key:
```bash
cf create-service-key Hackathon-xsuaa nl-bridge-key
cf service-key Hackathon-xsuaa nl-bridge-key
```

In BTP Cockpit → Connectivity → Destinations, create a destination for Joule → NL Bridge:

| Field | Value |
|---|---|
| Name | `NL-Bridge-Product` |
| Type | HTTP |
| URL | `https://<route from step 5>` |
| Authentication | `OAuth2UserTokenExchange` |
| Client ID | `clientid` from the service key |
| Client Secret | `clientsecret` from the service key |
| Token Service URL | `url` from the service key + `/oauth/token` |

### 7. Register as a Joule Action

In **Joule Studio** → **Actions** → **Create Action**:

1. **Name**: `ProductMasterNLBridge` (or any descriptive name)
2. **Destination**: `NL-Bridge-Product` (the destination created in Step 6)
3. **API Specification**: upload `openapi.json` from this directory
   - Joule reads the spec to understand the available endpoints, request/response schemas, and examples
   - It will automatically discover `POST /ask` and `GET /health`
4. Select `POST /ask` as the action endpoint
5. Map the Joule user input to the `question` field in the request body
6. Map the `answer` field from the response back to Joule's output

> **Why `openapi.json`?** Joule Studio requires an OpenAPI specification to understand how to call the service. The spec defines the request/response format, authentication scheme, and example payloads that Joule uses to construct calls correctly.

### 8. Configure a Joule Skill

Configure a simple Joule Skill that would accept a text `question` input and produce a text `response`.

![Joule Skill config](img/joule_skill.png)

Publish and deploy the skill to your environment as normally.

### 9. Control access via Joule Studio Environments

Access to the Joule Skill is managed in **SAP Build / Joule Studio**.

The NL Bridge validates that the incoming JWT is a genuine token from your XSUAA instance (correct issuer, valid signature, not expired). Who can actually invoke the Skill is controlled by the Joule Studio Environment:

1. In **SAP Build** → open the shared environment of your Joule Skill → **Share**
2. Set **Type** to `User Group` and enter the IAS user group name
3. Set authorization to `Execute`

To create the IAS user group:
1. **Cloud Identity Services (IAS)** → **User Management** → **Groups** → **Create**
2. Add the users who should have access to the Skill.
