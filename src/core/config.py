from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    discord_bot_token: str
    database_url: str
    webhook_secret: str = "default_secret"
    gemini_api_key_free: str
    gemini_api_key_paid: str
    
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

settings = Settings()
