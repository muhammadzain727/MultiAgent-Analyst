from dotenv import load_dotenv
from fastapi import FastAPI

from app.api.router import router
from app.core.lifespan import lifespan

load_dotenv()

app = FastAPI(title="MultiAgent Analyst", version="0.3.0", lifespan=lifespan)
app.include_router(router)
