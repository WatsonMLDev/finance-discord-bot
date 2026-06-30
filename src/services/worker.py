import asyncio
import logging
from src.core.queue_manager import transaction_queue
from src.bot.client import bot

logger = logging.getLogger(__name__)

async def process_transactions():
    """Background worker that continuously processes the transaction queue."""
    logger.info("Transaction queue worker started.")
    try:
        while True:
            # Wait for an item to be available in the queue
            payload = await transaction_queue.get()
            
            try:
                logger.info(f"Processing payload: {payload.model_dump()}")
                await asyncio.sleep(1)

            except Exception as e:
                logger.error(f"Error processing transaction payload: {e}", exc_info=True)
            finally:
                # Mark the task as done
                transaction_queue.task_done()
    except asyncio.CancelledError:
        logger.info("Transaction queue worker was cancelled.")
