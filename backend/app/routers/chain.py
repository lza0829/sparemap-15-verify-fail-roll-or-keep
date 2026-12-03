from __future__ import annotations
from pydantic import BaseModel, Field
from fastapi import APIRouter
from app.db import db
from app.services.chain import (
    arm_fault, chain_dashboard, list_chains, migrate_step, open_chain,
    readback_step, retry_round, rollback_chain, side_read,
)
from app.services.oracle import audit_chain

router = APIRouter()


class OpenIn(BaseModel):
    media_id: int = Field(ge=1)
    lbas: list[int]
    policy: str
    bag: str = "链退册15"


class StepIn(BaseModel):
    chain_id: int = Field(ge=1)
    lba: int = Field(ge=0)
    payload: str | None = None


class ReadbackIn(BaseModel):
    chain_id: int = Field(ge=1)
    lba: int = Field(ge=0)
    inject_fail: bool = False


class RollbackIn(BaseModel):
    chain_id: int = Field(ge=1)
    policy: str | None = None


class FaultIn(BaseModel):
    kind: str
    chain_id: int | None = None
    note: str = ""


class SideIn(BaseModel):
    media_id: int = Field(ge=1)
    lba: int = Field(ge=0)


@router.get("/链退/册")
def chains(bag: str | None = None):
    with db() as conn:
        return list_chains(conn, bag)


@router.post("/链退/开链")
def open_chain_ep(body: OpenIn):
    with db() as conn:
        return open_chain(conn, body.media_id, body.lbas, body.policy, body.bag)


@router.post("/链退/迁写")
def migrate_ep(body: StepIn):
    with db() as conn:
        return migrate_step(conn, body.chain_id, body.lba, body.payload)


@router.post("/链退/读回")
def readback_ep(body: ReadbackIn):
    with db() as conn:
        return readback_step(conn, body.chain_id, body.lba, body.inject_fail)


@router.post("/链退/回退")
def rollback_ep(body: RollbackIn):
    with db() as conn:
        return rollback_chain(conn, body.chain_id, body.policy)


@router.post("/链退/二轮")
def retry_ep(body: RollbackIn):
    with db() as conn:
        return retry_round(conn, body.chain_id)


@router.post("/链退/故障")
def fault_ep(body: FaultIn):
    with db() as conn:
        return arm_fault(conn, body.kind, body.chain_id, body.note)


@router.post("/链退/旁读")
def side_ep(body: SideIn):
    with db() as conn:
        return side_read(conn, body.media_id, body.lba)


@router.get("/链退/同屏/{chain_id}")
def dashboard_ep(chain_id: int):
    with db() as conn:
        return chain_dashboard(conn, chain_id)


@router.get("/链退/对拍/{chain_id}")
def audit_ep(chain_id: int):
    with db() as conn:
        return audit_chain(conn, chain_id)
