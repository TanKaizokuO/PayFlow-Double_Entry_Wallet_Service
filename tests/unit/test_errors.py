import httpx
from fastapi import FastAPI
from pydantic import BaseModel

from payflow.core.errors import (
    CATALOGUE,
    AppError,
    ErrorCode,
    problem_body,
    register_exception_handlers,
)
from payflow.middleware.request_context import RequestContextMiddleware


class Body(BaseModel):
    password: int


def build_app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/funds")
    async def funds() -> None:
        raise AppError(ErrorCode.WALLET_INSUFFICIENT_FUNDS, "not enough", balance_minor=1)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    @app.post("/body")
    async def body(payload: Body) -> None:
        return None

    return app


def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=build_app())
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


def test_every_code_has_a_status_and_title() -> None:
    assert set(CATALOGUE) == set(ErrorCode)


def test_problem_body_carries_code_and_request_id() -> None:
    error = AppError(ErrorCode.WALLET_INSUFFICIENT_FUNDS, "not enough")
    body = problem_body(error, "/v1/x", "req-1")
    assert body["code"] == "WALLET_INSUFFICIENT_FUNDS"
    assert body["request_id"] == "req-1"
    assert body["status"] == 422
    assert body["type"] == "https://payflow.dev/errors/wallet-insufficient-funds"


async def test_app_error_is_problem_json_with_the_supplied_request_id() -> None:
    async with client() as http:
        response = await http.get("/funds", headers={"X-Request-ID": "abc-123"})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["x-request-id"] == "abc-123"
    assert response.json()["request_id"] == "abc-123"
    assert response.json()["balance_minor"] == 1


async def test_bad_request_id_is_replaced() -> None:
    async with client() as http:
        response = await http.get("/funds", headers={"X-Request-ID": "x" * 65})
    assert response.headers["x-request-id"] != "x" * 65
    assert len(response.headers["x-request-id"]) == 32


async def test_validation_errors_do_not_echo_input() -> None:
    async with client() as http:
        response = await http.post("/body", json={"password": "hunter2-secret"})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert "hunter2-secret" not in response.text


async def test_unhandled_exception_is_a_bare_500() -> None:
    async with client() as http:
        response = await http.get("/boom")
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert "must not leak" not in response.text
    assert response.headers["x-request-id"] == response.json()["request_id"]


async def test_unknown_route_is_problem_json() -> None:
    async with client() as http:
        response = await http.get("/nope")
    assert response.status_code == 404
    assert response.json()["code"] == "RESOURCE_NOT_FOUND"
