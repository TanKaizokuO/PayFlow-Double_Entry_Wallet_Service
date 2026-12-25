from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response

from payflow.core.deps import current_claims
from payflow.schemas.auth import (
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserResponse,
)
from payflow.services import auth

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/register", status_code=201)
async def register(body: RegisterRequest) -> UserResponse:
    user = await auth.register(body.email, body.password)
    return UserResponse(**asdict(user))


@router.post("/login")
async def login(body: LoginRequest) -> TokenResponse:
    return TokenResponse(**asdict(await auth.login(body.email, body.password)))


@router.post("/refresh")
async def refresh(body: RefreshRequest) -> TokenResponse:
    return TokenResponse(**asdict(await auth.refresh(body.refresh_token)))


@router.post("/logout", status_code=204)
async def logout(
    body: RefreshRequest, claims: Annotated[dict[str, Any], Depends(current_claims)]
) -> Response:
    await auth.logout(claims, body.refresh_token)
    return Response(status_code=204)
