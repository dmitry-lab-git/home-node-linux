import uvicorn
from fastapi import FastAPI

from .config import settings
from .routes import router

app = FastAPI(title="home-node-linux", version="0.1.0")
from .ledger_batches import router as ledger_batches_router
app.include_router(router)
from .ledger_reconcile import router as ledger_reconcile_router
from .procurement_batches import router as procurement_batches_router
app.include_router(ledger_batches_router)
app.include_router(ledger_reconcile_router)
app.include_router(procurement_batches_router)


def run() -> None:
    uvicorn.run(
        "home_node_linux.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    run()
