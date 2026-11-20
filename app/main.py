import asyncio
import logging
import uvicorn
from fastapi import FastAPI
from app.config import DISCORD_TOKEN, PORT
from app.db import init_db
from app.oauth import router as oauth_router
from app.feed import router as feed_router
from app.bot import bot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

api = FastAPI(title="Discord Calendar Bot OAuth")
api.include_router(oauth_router)
api.include_router(feed_router)

@api.get("/health")
async def health():
    return {"status": "ok"}

async def main():
    if not DISCORD_TOKEN:
        raise RuntimeError("Set DISCORD_TOKEN in your .env file.")
    init_db()
    server = uvicorn.Server(uvicorn.Config(api, host="0.0.0.0", port=PORT, log_level="info"))
    api_task = asyncio.create_task(server.serve())
    try:
        await bot.start(DISCORD_TOKEN)
    finally:
        server.should_exit = True
        await api_task

if __name__ == "__main__":
    asyncio.run(main())
