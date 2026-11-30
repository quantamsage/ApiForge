"""A small local API for trying ApiForge without an external service.

It implements the sample Pet Store specification (``samples/petstore.yaml``)
plus a few endpoints that exercise the execution engine's protections.

Run it with::

    python scripts/mock_api.py               # http://127.0.0.1:9000
    python scripts/mock_api.py --port 9100   # another port

(or ``uvicorn scripts.mock_api:app --port 9000``)

then create a project with base URL ``http://127.0.0.1:9000`` and set::

    ALLOWED_TARGET_HOSTS=127.0.0.1:9000
    ALLOW_PRIVATE_NETWORK_TARGETS=true

The bearer token it accepts is ``MOCK_API_TOKEN`` (default ``demo-token``).
"""

import os
import time
from typing import Any

from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

TOKEN = os.environ.get("MOCK_API_TOKEN", "demo-token")

app = FastAPI(title="ApiForge mock Pet Store", docs_url=None, redoc_url=None, openapi_url=None)

_PETS: dict[int, dict[str, Any]] = {
    1: {"id": 1, "name": "Rex", "status": "available", "tags": ["dog"], "category": {"id": 1, "name": "Dogs"}},
    2: {"id": 2, "name": "Tom", "status": "sold", "tags": [], "category": {"id": 2, "name": "Cats"}},
}


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"code": status, "message": message}, status_code=status)


def _authorized(authorization: str | None) -> bool:
    return authorization == f"Bearer {TOKEN}"


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/pets")
def list_pets(limit: int = 20, status: str | None = None) -> Any:
    if not 1 <= limit <= 100:
        return _error(400, "limit must be between 1 and 100")
    pets = [p for p in _PETS.values() if status is None or p["status"] == status]
    return pets[:limit]


@app.post("/pets", status_code=201)
async def create_pet(request: Request, authorization: str | None = Header(default=None)) -> Any:
    if not _authorized(authorization):
        return _error(401, "missing or invalid bearer token")
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "body must be JSON")
    if not isinstance(body, dict) or not isinstance(body.get("name"), str) or not body["name"].strip():
        return _error(422, "name is required")
    pet_id = max(_PETS) + 1
    pet = {"id": pet_id, "name": body["name"], "status": body.get("status", "available"), "tags": [], "category": None}
    return JSONResponse(pet, status_code=201)  # not persisted: tests stay repeatable


@app.get("/pets/{pet_id}")
def get_pet(pet_id: str) -> Any:
    if not pet_id.isdigit() or int(pet_id) < 1:
        return _error(400, "petId must be a positive integer")
    pet = _PETS.get(int(pet_id))
    return pet if pet else _error(404, "pet not found")


@app.delete("/pets/{pet_id}")
def delete_pet(pet_id: str, authorization: str | None = Header(default=None)) -> Response:
    if not _authorized(authorization):
        return _error(401, "missing or invalid bearer token")
    if not pet_id.isdigit() or int(pet_id) not in _PETS:
        return _error(404, "pet not found")
    return Response(status_code=204)


@app.post("/store/orders", status_code=201)
async def create_order(request: Request) -> Any:
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "body must be JSON")
    quantity = body.get("quantity") if isinstance(body, dict) else None
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
        return _error(422, "quantity must be a positive integer")
    return JSONResponse({"id": 100, "petId": body.get("petId"), "quantity": quantity, "status": "placed"}, status_code=201)


# ---------------------------------------------------------------- engine edge cases


@app.get("/echo")
def echo(request: Request) -> dict[str, Any]:
    """Reflects headers and query back (useful to check credential redaction)."""
    return {"headers": dict(request.headers), "query": dict(request.query_params)}


@app.get("/slow")
def slow(seconds: float = 2.0) -> dict[str, float]:
    time.sleep(min(seconds, 10.0))
    return {"slept": seconds}


@app.get("/big")
def big(size: int = 3_000_000) -> PlainTextResponse:
    return PlainTextResponse("x" * min(size, 20_000_000))


@app.get("/not-json")
def not_json() -> PlainTextResponse:
    return PlainTextResponse("<html><body>definitely not JSON</body></html>", media_type="text/html")


@app.get("/redirect")
def redirect(to: str = "/health") -> RedirectResponse:
    """Open redirect on purpose: the engine must re-check every location."""
    return RedirectResponse(to, status_code=302)


def main(argv: list[str] | None = None) -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Local mock Pet Store API for trying ApiForge.")
    parser.add_argument("--host", default="127.0.0.1", help="interface to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=9000, help="port to listen on (default 9000)")
    args = parser.parse_args(argv)
    print(f"Mock Pet Store API on http://{args.host}:{args.port} (bearer token: {TOKEN})")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
