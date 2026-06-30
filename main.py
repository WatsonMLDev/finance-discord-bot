import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from src.bot.client import bot
from src.core.config import settings
from src.api.webhooks import router as webhooks_router
from src.services.worker import process_transactions

# Configure basic logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    logger.info("Starting up FastAPI application...")
    
    # 1. Start the transaction queue worker
    worker_task = asyncio.create_task(process_transactions())
    
    # 2. Start the Discord bot in the background
    bot_task = asyncio.create_task(bot.start(settings.discord_bot_token))
    
    yield  # Yield control back to FastAPI to handle requests
    
    # Shutdown actions
    logger.info("Shutting down FastAPI application...")
    
    # Cancel the background worker
    worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass
    
    # Close the Discord bot
    if not bot.is_closed():
        await bot.close()
    await bot_task

app = FastAPI(lifespan=lifespan, title="Finance Ledger API")

# Include routers
app.include_router(webhooks_router, prefix="/api", tags=["webhooks"])

if __name__ == "__main__":
    import uvicorn
    # For running from this file directly
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
