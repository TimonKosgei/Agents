"""
TrustNet Underwriter Agent — Masumi-ready
==========================================
Changes from v1:
  - issue_voucher() now calls Masumi /payment/create after minting
    the voucher, which funds the escrow and triggers Agrovet /start_job
  - Added GET /job_status/{job_id} so you can track Masumi payment state
  - Added masumi_client.py helper (imported below) for all Masumi API calls

Run:  uvicorn main:app --reload --port 4001
Docs: http://localhost:4001/docs
"""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
import httpx
import uuid
import os

app = FastAPI(
    title="TrustNet Underwriter Agent",
    description="Masumi-ready agent. Issues vouchers and funds Cardano escrow via Masumi.",
    version="2.0.0",
)

# ─── CONFIG ──────────────────────────────────────────────────────────────────
MASUMI_API          = os.getenv("MASUMI_API", "http://localhost:3000/api/v1")
MASUMI_JWT          = os.getenv("MASUMI_JWT", "your-jwt-here")
UNDERWRITER_AGENT_ID = os.getenv("UNDERWRITER_AGENT_ID", "agent_underwriter_mock")

# ─── IN-MEMORY STORE ─────────────────────────────────────────────────────────
credit_facility = {
    "balance_kes":  500_000.00,
    "currency":     "KES",
    "facility_name": "TrustNet AgriFin Credit Line",
}

# Vouchers keyed by voucher_id
vouchers: dict = {}

# Masumi job tracking keyed by job_id returned from Masumi
masumi_jobs: dict = {}


# ─── MODELS ───────────────────────────────────────────────────────────────────

class LoanDecision(BaseModel):
    """
    FarmerGraph sends this after scoring a farmer.
    The agrovet_masumi_agent_id is looked up from Neo4j (:AgriDealer node).
    """
    farmer_id: str
    farmer_name: str
    credit_score: float
    decision: str                   # "APPROVE" or "DECLINE"
    loan_amount_kes: float
    agrovet_id: str                 # Internal Agrovet ID (Neo4j node)
    agrovet_name: str
    agrovet_masumi_agent_id: str    # Masumi agent ID — looked up from Neo4j
    purpose: str = "seeds_fertiliser"


class Voucher(BaseModel):
    voucher_id: str
    farmer_id: str
    farmer_name: str
    agrovet_id: str
    agrovet_name: str
    amount_kes: float
    purpose: str
    status: str
    issued_at: str
    masumi_job_id: Optional[str] = None    # Set after Masumi payment is created
    redeemed_at: Optional[str] = None


class VoucherRedemptionUpdate(BaseModel):
    """Agrovet calls this (via its _confirm_to_underwriter helper) after redemption."""
    voucher_id: str
    redeemed_at: str
    confirmed_by: str


# ─── ENDPOINTS ────────────────────────────────────────────────────────────────

@app.get("/health")
def health_check():
    return {
        "status":           "ok",
        "agent":            "TrustNet Underwriter",
        "version":          "2.0.0",
        "credit_balance_kes": credit_facility["balance_kes"],
        "vouchers_issued":  len(vouchers),
        "masumi_jobs":      len(masumi_jobs),
    }


@app.get("/facility")
def get_facility_status():
    issued_total   = sum(v["amount_kes"] for v in vouchers.values() if v["status"] == "ISSUED")
    redeemed_total = sum(v["amount_kes"] for v in vouchers.values() if v["status"] == "REDEEMED")
    return {
        **credit_facility,
        "outstanding_kes": issued_total,
        "redeemed_kes":    redeemed_total,
        "available_kes":   credit_facility["balance_kes"] - issued_total,
    }


@app.post("/issue-voucher", response_model=Voucher, status_code=201)
async def issue_voucher(decision: LoanDecision):
    """
    Main trigger — FarmerGraph calls this on APPROVE.

    Steps:
      1. Validate decision is APPROVE
      2. Check credit facility balance
      3. Mint voucher (assign ID, status = ISSUED)
      4. Call Masumi /payment/create
           → Masumi locks ADA in Cardano escrow
           → Masumi calls Agrovet /start_job automatically
      5. Store the Masumi job_id on the voucher for tracking
      6. Return voucher
    """

    # Step 1
    if decision.decision != "APPROVE":
        raise HTTPException(
            status_code=400,
            detail=f"Decision is '{decision.decision}'. Only APPROVE triggers a voucher.",
        )

    # Step 2
    available = credit_facility["balance_kes"] - sum(
        v["amount_kes"] for v in vouchers.values() if v["status"] == "ISSUED"
    )
    if decision.loan_amount_kes > available:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Insufficient credit facility. "
                f"Requested: KES {decision.loan_amount_kes:,.2f}, "
                f"Available: KES {available:,.2f}"
            ),
        )

    # Step 3 — Mint voucher
    voucher_id = f"TN-{uuid.uuid4().hex[:8].upper()}"
    voucher = {
        "voucher_id":    voucher_id,
        "farmer_id":     decision.farmer_id,
        "farmer_name":   decision.farmer_name,
        "agrovet_id":    decision.agrovet_id,
        "agrovet_name":  decision.agrovet_name,
        "amount_kes":    decision.loan_amount_kes,
        "purpose":       decision.purpose,
        "status":        "ISSUED",
        "issued_at":     datetime.utcnow().isoformat(),
        "masumi_job_id": None,
        "redeemed_at":   None,
    }
    vouchers[voucher_id] = voucher

    print(f"\n[UNDERWRITER] Voucher minted: {voucher_id}")
    print(f"  Farmer  : {decision.farmer_name}")
    print(f"  Agrovet : {decision.agrovet_name}")
    print(f"  Amount  : KES {decision.loan_amount_kes:,.2f}\n")

    # Step 4 — Call Masumi to fund escrow + trigger Agrovet
    masumi_job_id = await _create_masumi_payment(decision, voucher_id)

    # Step 5 — Store job ID on voucher
    if masumi_job_id:
        voucher["masumi_job_id"] = masumi_job_id
        masumi_jobs[masumi_job_id] = {
            "job_id":     masumi_job_id,
            "voucher_id": voucher_id,
            "status":     "PAYMENT_INITIATED",
            "created_at": datetime.utcnow().isoformat(),
        }

    return voucher


@app.get("/vouchers")
def list_vouchers(status: Optional[str] = None):
    result = list(vouchers.values())
    if status:
        result = [v for v in result if v["status"] == status.upper()]
    return {"total": len(result), "vouchers": result}


@app.get("/vouchers/{voucher_id}")
def get_voucher(voucher_id: str):
    v = vouchers.get(voucher_id)
    if not v:
        raise HTTPException(status_code=404, detail=f"Voucher '{voucher_id}' not found.")
    return v


@app.patch("/vouchers/{voucher_id}/redeem")
def mark_redeemed(voucher_id: str, update: VoucherRedemptionUpdate):
    """
    Agrovet calls this (via _confirm_to_underwriter) after the farmer
    collects inputs. In the Masumi flow, the escrow has already released
    ADA to the Agrovet's wallet by the time this is called.
    """
    voucher = vouchers.get(voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail=f"Voucher '{voucher_id}' not found.")
    if voucher["status"] != "ISSUED":
        raise HTTPException(
            status_code=409,
            detail=f"Voucher is already '{voucher['status']}'.",
        )

    voucher["status"]      = "REDEEMED"
    voucher["redeemed_at"] = update.redeemed_at

    print(f"\n[UNDERWRITER] ✓ Voucher {voucher_id} confirmed REDEEMED")
    print(f"  Confirmed by : {update.confirmed_by}")
    print(f"  Redeemed at  : {update.redeemed_at}")
    print(f"  Escrow has already released KES {voucher['amount_kes']:,.2f} to Agrovet wallet.\n")

    return {"message": "Voucher marked REDEEMED.", "voucher": voucher}


@app.delete("/vouchers/{voucher_id}/cancel")
def cancel_voucher(voucher_id: str):
    voucher = vouchers.get(voucher_id)
    if not voucher:
        raise HTTPException(status_code=404, detail=f"Voucher '{voucher_id}' not found.")
    if voucher["status"] != "ISSUED":
        raise HTTPException(
            status_code=409,
            detail=f"Only ISSUED vouchers can be cancelled. Status: '{voucher['status']}'.",
        )
    voucher["status"] = "CANCELLED"
    print(f"\n[UNDERWRITER] Voucher cancelled: {voucher_id}\n")
    return {"message": "Voucher cancelled.", "voucher": voucher}


@app.get("/masumi-jobs")
def list_masumi_jobs():
    """Track the status of all Masumi payment jobs."""
    return {"total": len(masumi_jobs), "jobs": list(masumi_jobs.values())}


@app.get("/masumi-jobs/{job_id}/sync")
async def sync_masumi_job(job_id: str):
    """
    Manually sync the status of a Masumi job from the Masumi Node.
    Useful for debugging — Masumi normally pushes updates automatically.
    """
    job = masumi_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Masumi job '{job_id}' not found.")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{MASUMI_API}/payment/{job_id}",
                headers={"Authorization": f"Bearer {MASUMI_JWT}"},
            )
        if response.status_code == 200:
            data = response.json()
            job["masumi_status"] = data.get("status")
            job["last_synced"]   = datetime.utcnow().isoformat()
            return {"job": job, "masumi_response": data}
        else:
            return {"warning": "Masumi returned non-200", "status_code": response.status_code}
    except httpx.ConnectError:
        return {"warning": "Masumi Node not reachable. Is it running?"}


# ─── MASUMI HELPER ────────────────────────────────────────────────────────────

async def _create_masumi_payment(decision: LoanDecision, voucher_id: str) -> Optional[str]:
    """
    Calls Masumi /payment/create to:
      - Lock the ADA equivalent in a Cardano escrow smart contract
      - Automatically trigger Agrovet's /start_job with our metadata

    Returns the Masumi job_id if successful, None if Masumi is not
    reachable (local dev without Masumi Node running).

    KES → Lovelace conversion:
      Using a fixed demo rate: 1 ADA = KES 350
      1 ADA = 1,000,000 lovelace
      So KES 5,000 ≈ 14.28 ADA ≈ 14,285,714 lovelace
    """
    lovelace_amount = _kes_to_lovelace(decision.loan_amount_kes)

    payload = {
        "sender_agent_id":   UNDERWRITER_AGENT_ID,
        "receiver_agent_id": decision.agrovet_masumi_agent_id,
        "amount":            lovelace_amount,
        "unit":              "lovelace",
        # Everything in metadata gets forwarded to Agrovet's /start_job
        "metadata": {
            "voucher_id":   voucher_id,
            "farmer_id":    decision.farmer_id,
            "farmer_name":  decision.farmer_name,
            "amount_kes":   decision.loan_amount_kes,
            "purpose":      decision.purpose,
            "agrovet_name": decision.agrovet_name,
        },
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{MASUMI_API}/payment/create",
                json=payload,
                headers={"Authorization": f"Bearer {MASUMI_JWT}"},
            )

        if response.status_code == 201:
            data = response.json()
            job_id = data.get("job_id")
            print(f"[UNDERWRITER] ✓ Masumi payment created!")
            print(f"  Job ID     : {job_id}")
            print(f"  Lovelace   : {lovelace_amount:,}")
            print(f"  Escrow TX  : {data.get('tx_hash', 'pending')}\n")
            return job_id
        else:
            print(f"[UNDERWRITER] ✗ Masumi payment failed: {response.status_code}")
            print(f"  Response: {response.text}\n")
            return None

    except httpx.ConnectError:
        print(f"[UNDERWRITER] ⚠ Masumi Node not reachable (expected in local dev).")
        print(f"  Voucher is minted locally. Wire Masumi Node to enable escrow.\n")
        return None


def _kes_to_lovelace(amount_kes: float) -> int:
    """
    Convert KES to lovelace using a fixed demo exchange rate.
    In production: fetch live ADA/KES rate from an oracle or exchange API.

    Rate: 1 ADA = KES 350  (adjust as needed)
         1 ADA = 1,000,000 lovelace
    """
    ADA_PER_KES  = 1 / 350
    ada_amount   = amount_kes * ADA_PER_KES
    lovelace     = int(ada_amount * 1_000_000)
    return lovelace