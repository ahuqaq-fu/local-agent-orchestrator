from ipaddress import ip_address

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.security import verify_local_token


router = APIRouter(prefix="/api/direct-probe", dependencies=[Depends(verify_local_token)])


class ProbeSettings(BaseModel):
    bind: str = "127.0.0.1"
    port: int = Field(default=18443, ge=1, le=65535)
    cert: str | None = None
    key: str | None = None


@router.get("")
async def status(request: Request):
    return request.app.state.direct_probe.status()


@router.post("")
async def start(settings: ProbeSettings, request: Request):
    probe = request.app.state.direct_probe
    try:
        bind = str(ip_address(settings.bind))
        if bool(settings.cert) != bool(settings.key):
            raise ValueError("请同时填写证书链和私钥路径")
        probe.start(bind, settings.port, settings.cert, settings.key)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return probe.status()


@router.delete("")
async def stop(request: Request):
    probe = request.app.state.direct_probe
    probe.stop()
    return probe.status()
