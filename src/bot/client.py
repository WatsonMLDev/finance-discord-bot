import discord
from discord.ext import commands
import logging

logger = logging.getLogger(__name__)

class FinanceBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def on_ready(self):
        logger.info(f"Bot logged in as {self.user} (ID: {self.user.id})")

    async def on_message(self, message):
        # Ignore messages from the bot itself
        if message.author == self.user:
            return
        
        # In the future, this is where you can handle direct chat with the bot
        await self.process_commands(message)

bot = FinanceBot()
