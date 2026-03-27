"""
SAP Product Master NL Bridge
=============================
Flask service that accepts natural language questions about SAP S/4HANA
product master data, uses SAP AI Core (Claude) to determine which OData API
to call, executes the call via the BTP Destination service, and returns a
natural language answer.

Registered as a Joule Skill — Joule passes the logged-in user's JWT in
Authorization: Bearer. Supports any destination auth type (BasicAuthentication,
OAuth2, PrincipalPropagation).

Endpoints:
  POST /ask     Natural language question → natural language answer
  GET  /health  Liveness probe
"""

from __future__ import annotations

import json
import logging
import os
import sys
import functools
from typing import Any, Dict, Optional

import requests
from flask import Flask, request, jsonify
from cfenv import AppEnv
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Environment detection
# ---------------------------------------------------------------------------
local_testing = not bool(os.getenv("VCAP_SERVICES"))
env = AppEnv()

# ---------------------------------------------------------------------------
# AI Core initialisation
#
# Credential resolution order (first match wins):
#   1. Flat env vars  AICORE_BASE_URL / AICORE_AUTH_URL / AICORE_CLIENT_ID /
#                     AICORE_CLIENT_SECRET / AICORE_RESOURCE_GROUP
#      → Use this when AI Core is in a different BTP subaccount, or when
#        setting credentials via 'cf set-env' / .env file.
#   2. VCAP_SERVICES service binding  (AI_CORE_INSTANCE_NAME)
#      → Use this when AI Core is bound as a CF service in the same subaccount.
#   3. env_config.json  (local dev fallback)
# ---------------------------------------------------------------------------
AI_CORE_INSTANCE_NAME = os.getenv("AI_CORE_INSTANCE_NAME", "default_aicore")
AI_CORE_RESOURCE_GROUP = os.getenv("AI_CORE_RESOURCE_GROUP", "default")
CHAT_MODEL_NAME = os.getenv("CHAT_MODEL_NAME", "anthropic--claude-4.5-sonnet")
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "1024"))
TEMPERATURE = float(os.getenv("TEMPERATURE", "0.1"))

# --- Priority 1: flat env vars (cross-subaccount / cf set-env / .env) ------
if os.getenv("AICORE_BASE_URL") and os.getenv("AICORE_CLIENT_ID"):
    aicore_cfg = {
        "AICORE_BASE_URL":       os.environ["AICORE_BASE_URL"],
        "AICORE_AUTH_URL":       os.environ["AICORE_AUTH_URL"],
        "AICORE_CLIENT_ID":      os.environ["AICORE_CLIENT_ID"],
        "AICORE_CLIENT_SECRET":  os.environ["AICORE_CLIENT_SECRET"],
        "AICORE_RESOURCE_GROUP": os.getenv("AICORE_RESOURCE_GROUP", "default"),
    }
    logger.info("AI Core credentials loaded from environment variables")

# --- Priority 2: VCAP_SERVICES service binding (same subaccount) -----------
else:
    aicore_svc = env.get_service(name=AI_CORE_INSTANCE_NAME)
    if aicore_svc:
        creds = aicore_svc.credentials
        aicore_cfg = {
            "AICORE_BASE_URL":       creds["serviceurls"]["AI_API_URL"] + "/v2",
            "AICORE_AUTH_URL":       creds["url"] + "/oauth/token",
            "AICORE_CLIENT_ID":      creds["clientid"],
            "AICORE_CLIENT_SECRET":  creds["clientsecret"],
            "AICORE_RESOURCE_GROUP": AI_CORE_RESOURCE_GROUP,
        }
        logger.info("AI Core credentials loaded from VCAP_SERVICES (%s)", AI_CORE_INSTANCE_NAME)

    # --- Priority 3: env_config.json (local dev fallback) ------------------
    else:
        logger.warning("AI Core not found in env vars or VCAP_SERVICES, trying env_config.json")
        try:
            with open("env_config.json") as f:
                aicore_cfg = json.load(f)
            logger.info("AI Core credentials loaded from env_config.json")
        except Exception as exc:
            raise RuntimeError(
                "AI Core credentials not found. Provide one of:\n"
                "  1. Env vars: AICORE_BASE_URL, AICORE_AUTH_URL, AICORE_CLIENT_ID, "
                "AICORE_CLIENT_SECRET\n"
                f"  2. CF service binding: {AI_CORE_INSTANCE_NAME}\n"
                "  3. Local file: env_config.json"
            ) from exc

from ai_core_sdk.ai_core_v2_client import AICoreV2Client
from gen_ai_hub.proxy.gen_ai_hub_proxy import GenAIHubProxyClient
from gen_ai_hub.proxy.langchain.init_models import init_llm

ai_core_client = AICoreV2Client(
    base_url=aicore_cfg["AICORE_BASE_URL"],
    auth_url=aicore_cfg["AICORE_AUTH_URL"],
    client_id=aicore_cfg["AICORE_CLIENT_ID"],
    client_secret=aicore_cfg["AICORE_CLIENT_SECRET"],
    resource_group=aicore_cfg["AICORE_RESOURCE_GROUP"],
)
proxy_client = GenAIHubProxyClient(ai_core_client=ai_core_client)

llm = init_llm(
    CHAT_MODEL_NAME,
    proxy_client=proxy_client,
    max_tokens=MAX_TOKENS,
    temperature=TEMPERATURE,
    top_p=None,
)
logger.info("LLM initialised: %s (max_tokens=%d, temperature=%.1f)",
            CHAT_MODEL_NAME, MAX_TOKENS, TEMPERATURE)

# ---------------------------------------------------------------------------
# SAP Destination client (S/4HANA)
# ---------------------------------------------------------------------------
from sap_destination import SAPDestinationClient
from tool_executor import execute_tool
from tool_schema_prompt import TOOL_SELECTION_SYSTEM_PROMPT, build_answer_prompt

sap = SAPDestinationClient()

# ---------------------------------------------------------------------------
# XSUAA JWT validation
# ---------------------------------------------------------------------------
XSUAA_SERVICE_NAME = os.getenv("XSUAA_SERVICE_NAME", "Hackathon-xsuaa")
uaa_service: Optional[Dict[str, Any]] = None

if not local_testing:
    svc = env.get_service(name=XSUAA_SERVICE_NAME)
    if svc:
        uaa_service = svc.credentials
        logger.info("XSUAA loaded from VCAP_SERVICES (%s) — JWT validation ENABLED",
                    XSUAA_SERVICE_NAME)
    else:
        logger.warning("XSUAA service '%s' not found — JWT validation DISABLED", XSUAA_SERVICE_NAME)
else:
    logger.info("Local testing mode — JWT validation DISABLED")

def require_auth(f):
    """
    Decorator: validate XSUAA JWT signature and issuer when running on CF.

    Access control (who can use the Joule Skill) is managed via Joule Studio
    Environments / User Groups in IAS — no app-level scope check is needed here.
    """
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not local_testing and uaa_service:
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return jsonify({"error": "Unauthorized: Bearer token required"}), 401
            token = auth_header[7:]
            try:
                from sap import xssec
                xssec.create_security_context(token, uaa_service)
                logger.debug("JWT validated successfully")
            except Exception as exc:
                logger.warning("JWT validation failed: %s", exc)
                return jsonify({"error": f"Unauthorized: {exc}"}), 401
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__)

APP_NAME = "sap-product-nl-bridge"
APP_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

def select_tool(question: str) -> Dict[str, Any]:
    """
    Ask the LLM which S/4HANA tool to call for the given question.

    Returns a dict with keys:
      - "tool": tool name (str) or None
      - "args": dict of tool arguments (may be empty)
      - "reason": explanation if tool is None
    """
    from langchain_core.messages import SystemMessage, HumanMessage

    messages = [
        SystemMessage(content=TOOL_SELECTION_SYSTEM_PROMPT),
        HumanMessage(content=question),
    ]

    logger.info("Calling LLM for tool selection (question: %s)", question[:80])
    response = llm.invoke(messages)
    raw = response.content.strip()
    logger.debug("LLM tool selection response: %s", raw)

    # Strip markdown code fences if present
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("LLM returned non-JSON for tool selection: %s — %s", raw[:200], exc)
        return {"tool": None, "reason": f"Could not parse tool selection: {raw[:200]}"}

    return result


def generate_answer(question: str, tool_name: str, data: Any) -> str:
    """
    Ask the LLM to generate a natural language answer from S/4HANA data.
    """
    from langchain_core.messages import HumanMessage

    data_str = json.dumps(data, ensure_ascii=False, indent=2) if not isinstance(data, str) else data
    prompt = build_answer_prompt(question, tool_name, data_str)

    logger.info("Calling LLM for answer generation")
    response = llm.invoke([HumanMessage(content=prompt)])
    return response.content.strip()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/ask", methods=["POST"])
@require_auth
def ask():
    """
    Natural language question → natural language answer.

    Request body:
      {"question": "What is the base unit of product TG11?"}

    Response:
      {"answer": "The base unit of product TG11 is KG (Kilogram)."}

    When called by Joule as a Skill, the Authorization: Bearer <user-JWT>
    header is forwarded to the S/4HANA Destination service as X-user-token,
    enabling PrincipalPropagation (real user identity in S/4HANA audit logs).
    """
    data = request.get_json(silent=True)
    if not data or "question" not in data:
        return jsonify({"error": "Missing 'question' field in request body"}), 400

    question = str(data["question"]).strip()
    if not question:
        return jsonify({"error": "'question' must not be empty"}), 400

    # Extract user JWT for PrincipalPropagation
    auth_header = request.headers.get("Authorization", "")
    user_token: Optional[str] = auth_header[7:] if auth_header.startswith("Bearer ") else None
    if user_token:
        logger.info("User JWT present — will forward for PP token exchange")
    else:
        logger.info("No user JWT — using technical identity for S/4HANA")

    # Step 1: LLM selects which tool to call
    tool_selection = select_tool(question)
    tool_name = tool_selection.get("tool")

    if not tool_name:
        reason = tool_selection.get("reason", "I cannot answer that question with the available tools.")
        logger.info("LLM could not select a tool: %s", reason)
        return jsonify({"answer": reason}), 200

    tool_args = tool_selection.get("args", {})
    logger.info("LLM selected tool: %s args: %s", tool_name, tool_args)

    # Step 2: Execute the tool against S/4HANA
    try:
        result = execute_tool(sap, tool_name, tool_args, user_token=user_token)
    except ValueError as exc:
        # Invalid tool name or bad parameters — ask LLM to explain
        logger.warning("Tool execution error: %s", exc)
        return jsonify({"answer": f"Could not retrieve data: {exc}"}), 200
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        logger.warning("S/4HANA HTTP %s for tool %s", status, tool_name)
        if status == 404:
            return jsonify({"answer": "The requested resource was not found in S/4HANA."}), 200
        if status == 401:
            return jsonify({"answer": "Authentication failed. Check the S/4HANA destination credentials."}), 200
        if status == 403:
            return jsonify({"answer": "Access denied. The user does not have authorization for this resource in S/4HANA."}), 200
        return jsonify({"answer": f"S/4HANA returned an error (HTTP {status})."}), 200
    except RuntimeError as exc:
        logger.error("Runtime error executing tool %s: %s", tool_name, exc)
        return jsonify({"answer": f"Server error: {exc}"}), 500

    # Step 3: LLM generates natural language answer
    answer = generate_answer(question, tool_name, result)
    logger.info("Answer generated (%d chars)", len(answer))

    return jsonify({"answer": answer}), 200


@app.route("/health")
def health():
    """Liveness probe."""
    return jsonify({
        "status": "ok",
        "service": APP_NAME,
        "version": APP_VERSION,
        "model": CHAT_MODEL_NAME,
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5002"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"

    logger.info("Starting %s v%s on %s:%s", APP_NAME, APP_VERSION, host, port)
    logger.info("Model: %s", CHAT_MODEL_NAME)
    logger.info("S/4HANA destination: %s", os.getenv("DESTINATION_NAME", "(not set)"))
    logger.info("JWT validation: %s", "ENABLED" if uaa_service else "DISABLED")

    app.run(host=host, port=port, debug=debug, threaded=True)