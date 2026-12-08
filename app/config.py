from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/willu_financas"
    DATABASE_URL_SYNC: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/willu_financas"
    APP_TITLE: str = "Willu - Finanças Pessoais"
    DEBUG: bool = True
    PLUGGY_CLIENT_ID: str = ""
    PLUGGY_CLIENT_SECRET: str = ""

    # Ollama (LLM local para classificação e chat)
    OLLAMA_ENABLED: bool = False
    OLLAMA_URL: str = "http://ollama:11434"
    OLLAMA_MODEL: str = "qwen2.5:1.5b-instruct"
    OLLAMA_CHAT_MODEL: str = ""  # vazio = usa OLLAMA_MODEL
    OLLAMA_TIMEOUT: float = 30.0
    OLLAMA_KEEP_ALIVE: str = "10m"
    OLLAMA_CHAT_NUM_PREDICT: int = 400

    # .env também contém variáveis do docker-compose (DB_USER etc.)
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@lru_cache()
def get_settings() -> Settings:
    return Settings()
