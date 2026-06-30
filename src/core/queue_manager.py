import asyncio
from typing import Any

# A global queue to pass transactions from FastAPI webhooks to the background worker
transaction_queue: asyncio.Queue[Any] = asyncio.Queue()
