import logging
import json
from typing import Literal
from pydantic import BaseModel
import google.generativeai as genai
from google.api_core.exceptions import ResourceExhausted

from src.core.config import settings

logger = logging.getLogger(__name__)

# 3. Pydantic Output Schema
class TransactionDecision(BaseModel):
    vendor: str
    amount: float
    category: str
    confidence_score: float
    action: Literal["AUTO_APPROVE", "ESCALATE"]
    reasoning: str


# 2. Native Tool (Ledger History Search)
def search_ledger_history(amount: float, account_source: str) -> str:
    """
    Searches the ledger history for past transactions matching the amount and account source.
    """
    # TODO: Implement actual DB RAG search or direct query here. 
    # For now, this is a mock implementation.
    logger.info(f"Tool called: search_ledger_history(amount={amount}, account_source='{account_source}')")
    return f"Found past transaction for ${amount} on {account_source}: Netflix"


# 4. System Prompt
SYSTEM_PROMPT = """# SYSTEM ROLE
You are the core Classification Engine for a high-precision personal finance ledger. Your single job is to analyze an incoming raw transaction notification and map it to the correct ledger parameters.

# RETRIEVED MEMORY (RAG CONTEXT)
The following historical context, user rules, and past corrections were retrieved from the database for this vendor:
<memory>
{retrieved_memory}
</memory>

# CURRENT TRANSACTION PAYLOAD
- Extracted Amount: {extracted_amount}
- Extracted Account: {extracted_account}
- Raw Email Text: 
---
{raw_text}
---

# CLASSIFICATION RULES & EXPECTATIONS
1. If the `retrieved_memory` contains an explicit instruction matching this transaction's patterns, you MUST follow it blindly.
2. If the vendor is missing from the raw text but the amount matches a known subscription in the `retrieved_memory` or tool search, apply that vendor.
3. If the context is ambiguous, missing, or contradicts the current transaction amount/pattern, you must set action to ESCALATE.
4. If you lack information, use the `search_ledger_history` tool before deciding.
"""


def _get_model(use_paid: bool = False) -> genai.GenerativeModel:
    """Configures the Gemini SDK and returns a model instance equipped with tools."""
    api_key = settings.gemini_api_key_paid if use_paid else settings.gemini_api_key_free
    genai.configure(api_key=api_key)
    
    return genai.GenerativeModel(
        model_name="gemini-1.5-pro", # You can adjust to 1.5-flash for speed if desired
        tools=[search_ledger_history]
    )


# 1. Wrapper / Fallback & RAG Injection
def evaluate_transaction(raw_text: str, extracted_amount: float, extracted_account: str, retrieved_memory: str) -> dict:
    """
    Evaluates a transaction using Gemini to classify it based on RAG context.
    Attempts to use the FREE tier API key first, falling back to the PAID tier on ResourceExhausted (rate limits).
    """
    # Note: In production, the DB RAG search for `retrieved_memory` will be injected here (or passed in)
    # before this function is called.
    
    prompt = SYSTEM_PROMPT.format(
        retrieved_memory=retrieved_memory,
        extracted_amount=extracted_amount,
        extracted_account=extracted_account,
        raw_text=raw_text
    )

    generation_config = genai.GenerationConfig(
        response_mime_type="application/json",
        response_schema=TransactionDecision
    )

    try:
        model = _get_model(use_paid=False)
        response = model.generate_content(prompt, generation_config=generation_config)
        return json.loads(response.text)
    
    except ResourceExhausted as e:
        logger.warning(f"Free Gemini key rate-limited or exhausted ({e}). Retrying with PAID key.")
        
        model_paid = _get_model(use_paid=True)
        response_paid = model_paid.generate_content(prompt, generation_config=generation_config)
        return json.loads(response_paid.text)
