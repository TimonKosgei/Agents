"""
Agrovet Agent (Mock: Juja Farmers Centre)  — Masumi-ready
==========================================================
Changes from v1:
  - POST /receive-voucher  →  POST /start_job       (Masumi calls this)
  - Added POST /provide_result                       (Masumi polls this)
  - Added GET  /job_status/{job_id}                  (Masumi polls this)
  - _notify_underwriter_of_redemption() now makes a
    real HTTP call to Masumi to release the escrow

Run:  uvicorn main:app --reload --port 4002
Docs: http://localhost:4002/docs
"""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
import httpx
import os

app = FastAPI(
    title="Agrovet Agent — Juja Farmers Centre (Mock)",
    description="Masumi-ready agent. Receives /start_job from Masumi, redeems vouchers, signals /provide_result.",
    version="2.0.0",
)

# ─── CONFIG ──────────────────────────────────────────────────────────────────
# Your local Masumi Node URL
MASUMI_API      = os.getenv("MASUMI_API", "http://localhost:3000/api/v1")
MASUMI_JWT      = os.getenv("MASUMI_JWT", "your-jwt-here")
AGROVET_AGENT_ID = os.getenv("AGROVET_AGENT_ID", "agent_agrovet_mock")

# Underwriter URL — used to confirm redemption on their side
UNDERWRITER_URL = os.getenv("UNDERWRITER_URL", "http://localhost:4001")

# ─── IN-MEMORY STORE ─────────────────────────────────────────────────────────
# Keyed by job_id (assigned by Masumi). Each job holds the voucher + status.
jobs: dict = {}

inventory = {
    "urea_50kg":    {"name": "Urea Fertiliser (50kg)", "price_kes": 3_200, "stock": 150},
    "dap_50kg":     {"name": "DAP Fertiliser (50kg)",  "price_kes": 4_100, "stock": 80},
    "maize_seeds":  {"name": "Maize Seeds (5kg)",      "price_kes": 650,   "stock": 200},
    "wheat_seeds":  {"name": "Wheat Seeds (5kg)",      "price_kes": 720,   "stock": 60},
    "herbicide_1l": {"name": "Herbicide (1 litre)",    "price_kes": 900,   "stock": 100},
}


# ─── MODELS ───────────────────────────────────────────────────────────────────

class StartJobRequest(BaseModel):
    """
    Masumi sends this to POST /start_job after the escrow is funded.
    Previously this was IncomingVoucher on POST /receive-voucher.
    The 'metadata' field carries our custom voucher data.
    """
    job_id: str                   # Masumi-assigned job ID
    payment_tx_hash: str          # Cardano escrow transaction hash
    sender_agent_id: str          # TrustNet Underwriter's agent ID
    amount_lovelace: int          # Amount locked in escrow
    metadata: dict                # Our custom data: voucher_id, farmer info, etc.


class RedemptionRequest(BaseModel):
    """Shopkeeper submits this when the farmer arrives to collect inputs."""
    job_id: str
    items_dispensed: list[dict]   # e.g. [{"item_id": "maize_seeds", "qty": 2}]
    dispensed_by: str


class ProvideResultRequest(BaseModel):
    """
    Masumi calls POST /provide_result to signal it wants the final result.
    We respond with the job outcome.
    """
    job_id: str


# ─── MASUMI-REQUIRED ENDPOINTS ───────────────────────────────────────────────

@app.get("/health")
def health_check():
    """Masumi pings this to confirm the agent is alive."""
    return {
        "status": "ok",
        "agent": "Juja Farmers Centre (Mock Agrovet)",
        "version": "2.0.0",
        "jobs_received": len(jobs),
        "jobs_completed": sum(1 for j in jobs.values() if j["status"] == "COMPLETED"),
    }


@app.post("/start_job", status_code=201)
def start_job(request: StartJobRequest):
    """
    *** MASUMI CALLS THIS ***

    Masumi calls this automatically after:
      1. Underwriter called Masumi /payment/create
      2. Masumi locked the ADA in escrow on Cardano

    What we do:
      1. Extract voucher data from metadata
      2. Record the job locally
      3. Notify the shopkeeper (mock SMS)
      4. Return acceptance — Masumi knows we received the job
    """

    # Guard against duplicate job
    if request.job_id in jobs:
        raise HTTPException(
            status_code=409,
            detail=f"Job '{request.job_id}' already received."
        )

    # Extract our voucher data from the metadata Masumi forwarded
    meta = request.metadata
    voucher_id  = meta.get("voucher_id")
    farmer_id   = meta.get("farmer_id")
    farmer_name = meta.get("farmer_name")
    amount_kes  = meta.get("amount_kes")
    purpose     = meta.get("purpose", "seeds_fertiliser")

    # Record the job
    jobs[request.job_id] = {
        "job_id":           request.job_id,
        "payment_tx_hash":  request.payment_tx_hash,
        "voucher_id":       voucher_id,
        "farmer_id":        farmer_id,
        "farmer_name":      farmer_name,
        "amount_kes":       amount_kes,
        "amount_lovelace":  request.amount_lovelace,
        "purpose":          purpose,
        "status":           "PENDING_REDEMPTION",
        "received_at":      datetime.utcnow().isoformat(),
        "redeemed_at":      None,
        "items_dispensed":  [],
        "dispensed_by":     None,
    }

    # Notify shopkeeper
    _notify_shopkeeper(farmer_name, farmer_id, voucher_id, amount_kes, request.payment_tx_hash)

    return {
        "job_id":  request.job_id,
        "status":  "ACCEPTED",
        "message": "Voucher received. Shopkeeper notified. Awaiting farmer redemption.",
    }


@app.get("/job_status/{job_id}")
def job_status(job_id: str):
    """
    *** MASUMI POLLS THIS ***

    Masumi polls this after /start_job to check if the job is done.
    Once it sees status = COMPLETED, it releases the escrow to our wallet.
    """
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")

    return {
        "job_id":       job_id,
        "status":       job["status"],    # PENDING_REDEMPTION | COMPLETED | FAILED
        "voucher_id":   job["voucher_id"],
        "farmer_name":  job["farmer_name"],
        "redeemed_at":  job["redeemed_at"],
    }


@app.post("/provide_result")
def provide_result(request: ProvideResultRequest):
    """
    *** MASUMI CALLS THIS ***

    Masumi calls this to collect the final result of a completed job.
    We return a summary of what was dispensed.
    """
    job = jobs.get(request.job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{request.job_id}' not found.")
    if job["status"] != "COMPLETED":
        raise HTTPException(
            status_code=400,
            detail=f"Job is '{job['status']}', not yet COMPLETED."
        )

    return {
        "job_id":          request.job_id,
        "voucher_id":      job["voucher_id"],
        "farmer_name":     job["farmer_name"],
        "items_dispensed": job["items_dispensed"],
        "dispensed_by":    job["dispensed_by"],
        "redeemed_at":     job["redeemed_at"],
        "result":          "SUCCESS — inputs dispensed to farmer.",
    }


# ─── OPERATIONAL ENDPOINTS (shopkeeper uses these) ────────────────────────────

@app.get("/inventory")
def get_inventory():
    """View current stock."""
    return {"inventory": list(inventory.values())}


@app.get("/jobs")
def list_jobs(status: Optional[str] = None):
    """List all jobs. Filter by status: PENDING_REDEMPTION, COMPLETED, FAILED."""
    result = list(jobs.values())
    if status:
        result = [j for j in result if j["status"] == status.upper()]
    return {"total": len(result), "jobs": result}


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    """Get a single job's full details."""
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return job


@app.post("/jobs/{job_id}/redeem")
async def redeem_voucher(job_id: str, request: RedemptionRequest):
    """
    Shopkeeper calls this when the farmer arrives.

    Steps:
      1. Validate the job exists and is PENDING
      2. Check items are in stock and within voucher value
      3. Deduct stock
      4. Mark job COMPLETED
      5. Call Masumi /complete_job  →  escrow releases ADA to our wallet
      6. Confirm redemption to the Underwriter
    """
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    if job["status"] != "PENDING_REDEMPTION":
        raise HTTPException(
            status_code=409,
            detail=f"Job status is '{job['status']}'. Cannot redeem."
        )

    # Validate items + cost
    total_cost = 0.0
    validated_items = []

    for item in request.items_dispensed:
        item_id = item.get("item_id")
        qty     = item.get("qty", 1)

        if item_id not in inventory:
            raise HTTPException(status_code=400, detail=f"Unknown item: '{item_id}'")

        stock_item = inventory[item_id]

        if stock_item["stock"] < qty:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient stock for '{stock_item['name']}'. "
                    f"Requested: {qty}, Available: {stock_item['stock']}"
                ),
            )

        line_total = stock_item["price_kes"] * qty
        total_cost += line_total
        validated_items.append({
            "item_id":       item_id,
            "name":          stock_item["name"],
            "qty":           qty,
            "unit_price_kes": stock_item["price_kes"],
            "line_total_kes": line_total,
        })

    if total_cost > job["amount_kes"]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Items total KES {total_cost:,.2f} exceeds voucher "
                f"value KES {job['amount_kes']:,.2f}."
            ),
        )

    # Deduct stock
    for item in request.items_dispensed:
        inventory[item["item_id"]]["stock"] -= item.get("qty", 1)

    # Mark completed
    redeemed_at = datetime.utcnow().isoformat()
    job["status"]          = "COMPLETED"
    job["redeemed_at"]     = redeemed_at
    job["items_dispensed"] = validated_items
    job["dispensed_by"]    = request.dispensed_by

    print(f"\n[AGROVET] Voucher redeemed!")
    print(f"  Job ID     : {job_id}")
    print(f"  Farmer     : {job['farmer_name']}")
    print(f"  Items      : {[i['name'] for i in validated_items]}")
    print(f"  Total Cost : KES {total_cost:,.2f}")
    print(f"  Change     : KES {job['amount_kes'] - total_cost:,.2f}")
    print(f"  Dispensed  : {redeemed_at}\n")

    # ── Step 5: Tell Masumi the job is done → escrow releases ADA ──
    masumi_ok = await _signal_masumi_complete(job_id)

    # ── Step 6: Confirm to Underwriter so they mark voucher REDEEMED ──
    underwriter_ok = await _confirm_to_underwriter(
        job["voucher_id"], redeemed_at, request.dispensed_by
    )

    return {
        "message":         "Voucher redeemed. Inputs dispensed to farmer.",
        "job_id":          job_id,
        "voucher_id":      job["voucher_id"],
        "farmer_name":     job["farmer_name"],
        "items_dispensed": validated_items,
        "total_cost_kes":  total_cost,
        "change_kes":      job["amount_kes"] - total_cost,
        "redeemed_at":     redeemed_at,
        "masumi_notified": masumi_ok,
        "underwriter_notified": underwriter_ok,
    }


# ─── INTERNAL HELPERS ─────────────────────────────────────────────────────────

def _notify_shopkeeper(farmer_name, farmer_id, voucher_id, amount_kes, tx_hash):
    """Mock SMS/WhatsApp to shopkeeper. Replace with Africa's Talking in production."""
    print(f"\n[AGROVET] ── SHOPKEEPER NOTIFICATION ──────────────")
    print(f"  New voucher incoming!")
    print(f"  Farmer     : {farmer_name} (ID: {farmer_id})")
    print(f"  Voucher ID : {voucher_id}")
    print(f"  Value      : KES {amount_kes:,.2f}")
    print(f"  Escrow TX  : {tx_hash}")
    print(f"  → Farmer will arrive to collect inputs. Prepare stock.\n")


async def _signal_masumi_complete(job_id: str) -> bool:
    """
    Calls Masumi /payment/complete to signal the job is done.
    Masumi sees this and releases the escrowed ADA to our wallet.

    When Masumi Node is not running (local dev), this gracefully
    logs a warning and continues — your business logic still works.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{MASUMI_API}/payment/complete",
                json={"job_id": job_id, "agent_id": AGROVET_AGENT_ID},
                headers={"Authorization": f"Bearer {MASUMI_JWT}"},
            )
        if response.status_code == 200:
            print(f"[AGROVET] ✓ Masumi notified — escrow releasing ADA to our wallet.")
            return True
        else:
            print(f"[AGROVET] ✗ Masumi signal failed: {response.status_code} {response.text}")
            return False
    except httpx.ConnectError:
        print(f"[AGROVET] ⚠ Masumi Node not reachable (expected in local dev). Skipping.")
        return False


async def _confirm_to_underwriter(voucher_id: str, redeemed_at: str, confirmed_by: str) -> bool:
    """
    Calls the Underwriter's PATCH /vouchers/{id}/redeem so it
    marks the voucher REDEEMED on its side too.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.patch(
                f"{UNDERWRITER_URL}/vouchers/{voucher_id}/redeem",
                json={
                    "voucher_id":   voucher_id,
                    "redeemed_at":  redeemed_at,
                    "confirmed_by": confirmed_by,
                },
            )
        if response.status_code == 200:
            print(f"[AGROVET] ✓ Underwriter confirmed — voucher {voucher_id} marked REDEEMED.")
            return True
        else:
            print(f"[AGROVET] ✗ Underwriter confirmation failed: {response.status_code}")
            return False
    except httpx.ConnectError:
        print(f"[AGROVET] ⚠ Underwriter not reachable. Skipping confirmation.")
        return False