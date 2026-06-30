from fastapi import APIRouter, HTTPException, Request, Header, status
from pydantic import BaseModel
from typing import Any, Dict
from src.core.queue_manager import transaction_queue
from src.core.config import settings
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

class WebhookPayload(BaseModel):
    email_id: str
    subject: str
    raw_markdown: str

@router.post("/transactions", status_code=status.HTTP_202_ACCEPTED)
async def receive_transaction(
    payload: WebhookPayload,
    x_webhook_secret: str = Header(None)
):
    # Basic security check
    if x_webhook_secret != settings.webhook_secret:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    
    # Push payload to the asyncio Queue
    await transaction_queue.put(payload)
    logger.info(f"Received transaction webhook {payload.email_id} and added to queue.")
    
    return {"status": "queued"}
