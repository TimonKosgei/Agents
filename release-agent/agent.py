#!/usr/bin/env python3
"""
FarmerGraph - Agrovet Agent Logic
Masumi Agent-Pays-Agent | TrustNet Closed-Loop Voucher System

Responsibilities:
- Receive voucher redemption requests from farmers
- Validate voucher against FarmerGraph FastAPI scoring endpoint
- Confirm or reject input delivery
- Record delivery confirmation back to FarmerGraph
"""

import os
import logging
import httpx
from datetime import datetime, timezone

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ── Environment config ────────────────────────────────────────────────────────
FARMERGRAPH_API_URL = os.getenv("FARMERGRAPH_API_URL", "http://localhost:8000")
FARMERGRAPH_API_KEY = os.getenv("FARMERGRAPH_API_KEY", "")
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "30"))

# Voucher status constants
STATUS_VALID     = "valid"
STATUS_REDEEMED  = "redeemed"
STATUS_EXPIRED   = "expired"
STATUS_INVALID   = "invalid"


# ── Helper: call FarmerGraph API ──────────────────────────────────────────────

def _headers() -> dict:
    """Build auth headers for FarmerGraph API calls."""
    headers = {"Content-Type": "application/json"}
    if FARMERGRAPH_API_KEY:
        headers["X-API-Key"] = FARMERGRAPH_API_KEY
    return headers


async def validate_voucher(voucher_code: str, farmer_id: str) -> dict:
    """
    Check voucher validity against FarmerGraph.

    Returns:
        {
            "status": "valid" | "redeemed" | "expired" | "invalid",
            "farmer_id": str,
            "approved_amount": float,       # approved loan amount in KES
            "approved_inputs": list[str],   # e.g. ["maize_seed_5kg", "urea_50kg"]
            "agrovet_id": str,
            "expiry": str                   # ISO datetime
        }
    """
    url = f"{FARMERGRAPH_API_URL}/api/v1/vouchers/{voucher_code}/validate"
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.get(url, headers=_headers(), params={"farmer_id": farmer_id})
        response.raise_for_status()
        return response.json()


async def confirm_delivery(
    voucher_code: str,
    farmer_id: str,
    quantity_delivered: str,
    agrovet_agent_identifier: str
) -> dict:
    """
    Record confirmed input delivery in FarmerGraph.
    This updates the farmer's repayment graph node and closes the voucher.

    Returns:
        {
            "success": bool,
            "delivery_id": str,
            "neo4j_node_updated": bool,
            "message": str
        }
    """
    url = f"{FARMERGRAPH_API_URL}/api/v1/vouchers/{voucher_code}/confirm-delivery"
    payload = {
        "farmer_id": farmer_id,
        "quantity_delivered": quantity_delivered,
        "agrovet_agent_identifier": agrovet_agent_identifier,
        "confirmed_at": datetime.now(timezone.utc).isoformat()
    }
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.post(url, headers=_headers(), json=payload)
        response.raise_for_status()
        return response.json()


async def reject_delivery(voucher_code: str, farmer_id: str, reason: str) -> dict:
    """
    Record a rejected delivery attempt in FarmerGraph.
    Keeps the voucher open so the farmer can retry at another agrovet.
    """
    url = f"{FARMERGRAPH_API_URL}/api/v1/vouchers/{voucher_code}/reject-delivery"
    payload = {
        "farmer_id": farmer_id,
        "reason": reason,
        "rejected_at": datetime.now(timezone.utc).isoformat()
    }
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.post(url, headers=_headers(), json=payload)
        response.raise_for_status()
        return response.json()


# ── Core agent logic ──────────────────────────────────────────────────────────

async def process_job(identifier_from_purchaser: str, input_data: dict):
    """
    Agrovet agent job handler.

    Called by Masumi when a farmer pays to redeem a voucher.

    Args:
        identifier_from_purchaser: Masumi payment identifier (purchaser side)
        input_data: {
            "voucher_code": str,        # TrustNet voucher code
            "farmer_id": str,           # Farmer's FarmerGraph node ID
            "quantity_delivered": str   # e.g. "5kg maize seed + 50kg urea"
        }

    Returns:
        dict with delivery outcome
    """
    logger.info(f"[Agrovet] New job from purchaser: {identifier_from_purchaser}")

    # ── 1. Extract and validate inputs ────────────────────────────────────────
    voucher_code       = input_data.get("voucher_code", "").strip()
    farmer_id          = input_data.get("farmer_id", "").strip()
    quantity_delivered = input_data.get("quantity_delivered", "").strip()

    if not voucher_code:
        logger.warning("[Agrovet] Missing voucher_code in input_data")
        return {
            "status": "error",
            "message": "Missing required field: voucher_code"
        }

    if not farmer_id:
        logger.warning("[Agrovet] Missing farmer_id in input_data")
        return {
            "status": "error",
            "message": "Missing required field: farmer_id"
        }

    if not quantity_delivered:
        logger.warning("[Agrovet] Missing quantity_delivered in input_data")
        return {
            "status": "error",
            "message": "Missing required field: quantity_delivered"
        }

    # ── 2. Validate voucher against FarmerGraph ───────────────────────────────
    logger.info(f"[Agrovet] Validating voucher {voucher_code} for farmer {farmer_id}")

    try:
        voucher = await validate_voucher(voucher_code, farmer_id)
    except httpx.HTTPStatusError as e:
        logger.error(f"[Agrovet] FarmerGraph API error during validation: {e.response.status_code} - {e.response.text}")
        return {
            "status": "error",
            "message": f"FarmerGraph validation service error: {e.response.status_code}"
        }
    except httpx.RequestError as e:
        logger.error(f"[Agrovet] Could not reach FarmerGraph API: {e}")
        return {
            "status": "error",
            "message": "Could not reach FarmerGraph scoring service. Please retry."
        }

    voucher_status = voucher.get("status", STATUS_INVALID)

    # ── 3. Handle invalid / expired / already redeemed vouchers ──────────────
    if voucher_status == STATUS_REDEEMED:
        logger.warning(f"[Agrovet] Voucher {voucher_code} already redeemed")
        await reject_delivery(
            voucher_code, farmer_id,
            reason="Voucher already redeemed"
        )
        return {
            "status": "rejected",
            "voucher_code": voucher_code,
            "farmer_id": farmer_id,
            "reason": "This voucher has already been redeemed. Contact your loan officer."
        }

    if voucher_status == STATUS_EXPIRED:
        logger.warning(f"[Agrovet] Voucher {voucher_code} has expired")
        await reject_delivery(
            voucher_code, farmer_id,
            reason="Voucher expired"
        )
        return {
            "status": "rejected",
            "voucher_code": voucher_code,
            "farmer_id": farmer_id,
            "reason": f"Voucher expired on {voucher.get('expiry', 'unknown date')}. Contact your loan officer."
        }

    if voucher_status == STATUS_INVALID:
        logger.warning(f"[Agrovet] Voucher {voucher_code} is invalid")
        await reject_delivery(
            voucher_code, farmer_id,
            reason="Voucher not found or farmer ID mismatch"
        )
        return {
            "status": "rejected",
            "voucher_code": voucher_code,
            "farmer_id": farmer_id,
            "reason": "Invalid voucher code or farmer ID mismatch. Verify and retry."
        }

    # ── 4. Voucher is valid — confirm delivery ────────────────────────────────
    if voucher_status == STATUS_VALID:
        logger.info(
            f"[Agrovet] Voucher {voucher_code} valid. "
            f"Approved inputs: {voucher.get('approved_inputs')}. "
            f"Confirming delivery of: {quantity_delivered}"
        )

        try:
            confirmation = await confirm_delivery(
                voucher_code=voucher_code,
                farmer_id=farmer_id,
                quantity_delivered=quantity_delivered,
                agrovet_agent_identifier=identifier_from_purchaser
            )
        except httpx.HTTPStatusError as e:
            logger.error(f"[Agrovet] Delivery confirmation failed: {e.response.status_code} - {e.response.text}")
            return {
                "status": "error",
                "message": f"Delivery confirmation failed at FarmerGraph: {e.response.status_code}"
            }
        except httpx.RequestError as e:
            logger.error(f"[Agrovet] Could not reach FarmerGraph API for confirmation: {e}")
            return {
                "status": "error",
                "message": "Could not confirm delivery with FarmerGraph. Please retry."
            }

        if not confirmation.get("success"):
            logger.error(f"[Agrovet] FarmerGraph rejected delivery confirmation: {confirmation.get('message')}")
            return {
                "status": "error",
                "message": confirmation.get("message", "Delivery confirmation rejected by FarmerGraph.")
            }

        logger.info(f"[Agrovet] Delivery confirmed. Delivery ID: {confirmation.get('delivery_id')}")

        return {
            "status": "confirmed",
            "voucher_code": voucher_code,
            "farmer_id": farmer_id,
            "delivery_id": confirmation.get("delivery_id"),
            "quantity_delivered": quantity_delivered,
            "approved_inputs": voucher.get("approved_inputs", []),
            "approved_amount_kes": voucher.get("approved_amount"),
            "neo4j_node_updated": confirmation.get("neo4j_node_updated", False),
            "confirmed_at": datetime.now(timezone.utc).isoformat(),
            "message": "Input delivery confirmed and recorded on FarmerGraph. Loan repayment schedule activated."
        }

    # ── 5. Unexpected status fallback ─────────────────────────────────────────
    logger.error(f"[Agrovet] Unexpected voucher status from FarmerGraph: {voucher_status}")
    return {
        "status": "error",
        "message": f"Unexpected voucher status: {voucher_status}. Contact FarmerGraph support."
    }