"""FastAPI 入口：EVPN MAC 断路演练服务（单进程，内存态）。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import __version__
from .models import (
    BatchNextHopsIn,
    ImportBatchIn,
    ProxyArpBatchIn,
    RestoreSegmentIn,
    WithdrawSegmentIn,
)
from .store import ConflictError, EvpnStore, NotFoundError
from .norm import NormalizeError

DEFAULT_SEED = Path(__file__).resolve().parent.parent / "data" / "evpn_seed.json"

store = EvpnStore()


def _load_default_seed() -> None:
    if os.getenv("SEED_ON_START", "1") == "0":
        return
    seed_path = Path(os.getenv("SEED_FILE", str(DEFAULT_SEED)))
    if seed_path.exists():
        store.load_seed_file(seed_path)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _load_default_seed()
    yield


app = FastAPI(
    title="EVPN MAC 断路演练服务",
    description=(
        "导入远端交换机看到的 all-active EVPN Type-1/Type-2 通告，"
        "演算接入链路（段级 Type-1）撤回前后各 VNI 的 MAC 下一跳损失，"
        "并对值班员按 VNI 批查的目标 IPv4 给出代理 ARP 代答/泛洪判定。\n\n"
        "- Type-2 唯一确定 (VNI, MAC) 归属的 ESI，且最多携带一个 IPv4 地址\n"
        "- VTEP 必须同时有段级 + VNI 级 Type-1 才是该 ESI 下的下一跳\n"
        "- 撤回段级通告不扫描 MAC 明细，也不扫描 IPv4 绑定，重复撤回报零变化\n"
        "- `/api/v1/next-hops/query` 整批读取同一生效快照\n"
        "- `/api/v1/proxy-arp/query` 按目标 IPv4 整批判定代答："
        "多 MAC 声明同址即冲突，唯一声明且有有效下一跳才返回 MAC"
    ),
    version=__version__,
    lifespan=lifespan,
)


# ----------------------------------------------------------- error handlers
@app.exception_handler(ConflictError)
async def conflict_handler(_request: Request, exc: ConflictError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": "evpn_conflict", "message": str(exc), "details": exc.errors},
    )


@app.exception_handler(NotFoundError)
async def not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "not_found", "message": str(exc)})


@app.exception_handler(NormalizeError)
async def normalize_handler(_request: Request, exc: NormalizeError) -> JSONResponse:
    return JSONResponse(
        status_code=400, content={"error": "bad_identifier", "message": str(exc)}
    )


# --------------------------------------------------------------------- meta
@app.get("/healthz", tags=["ops"])
def healthz() -> dict[str, str]:
    return {"status": "ok", "state_version": str(store.current_version())}


@app.get("/", tags=["ops"])
def root() -> dict[str, object]:
    return {
        "service": "evpn-mac-break-drill",
        "version": __version__,
        "docs": "/docs",
        "health": "/healthz",
        "try_script": "scripts/try_requests.sh",
        "endpoints": [
            "GET  /api/v1/meta",
            "POST /api/v1/advertisements/import",
            "POST /api/v1/admin/reset",
            "POST /api/v1/withdrawals/segment",
            "POST /api/v1/withdrawals/segment/restore",
            "GET  /api/v1/withdrawals",
            "POST /api/v1/next-hops/query",
            "GET  /api/v1/next-hops",
            "POST /api/v1/proxy-arp/query",
            "GET  /api/v1/macs",
            "GET  /api/v1/vnis/summary",
        ],
    }


@app.get("/api/v1/meta", tags=["state"])
def meta() -> dict[str, object]:
    return store.meta()


# ------------------------------------------------------------------- import
@app.post("/api/v1/advertisements/import", tags=["state"], status_code=200)
def import_advertisements(batch: ImportBatchIn) -> dict[str, object]:
    """合并/替换导入一批远端交换机看到的 EVPN 通告。"""
    return store.import_batch(batch)


@app.post("/api/v1/admin/reset", tags=["state"])
def reset_state(
    seed: str = Query(
        default="default",
        description="default=重新载入内置演练数据；empty=清空；body=用请求体作为新表(replace)",
    ),
    batch: Optional[ImportBatchIn] = None,
) -> dict[str, object]:
    """把服务恢复到“撤回前”的演练起点。"""
    if batch is not None:
        batch.mode = "replace"
        result = store.import_batch(batch)
        result["reset"] = "body"
        return result
    if seed == "empty":
        result = store.reset_empty()
        return {"reset": "empty", **result}
    seed_path = Path(os.getenv("SEED_FILE", str(DEFAULT_SEED)))
    result = store.load_seed_file(seed_path)
    return {"reset": "default-seed", "seed_file": str(seed_path), **result}


# -------------------------------------------------------------- withdrawals
@app.post("/api/v1/withdrawals/segment", tags=["withdrawal"])
def withdraw_segment(req: WithdrawSegmentIn) -> dict[str, object]:
    """撤回指定 VTEP 在一个 ESI 的段级 Type-1（保留 Type-2）。

    返回逐 VNI 的 ``lost_next_hop_macs`` 与
    ``now_without_next_hop_macs``。重复调用返回 ``changed=false`` 与零计数。
    """
    return store.withdraw_segment(req.esi, req.vtep, dry_run=req.dry_run)


@app.post("/api/v1/withdrawals/segment/restore", tags=["withdrawal"])
def restore_segment(req: RestoreSegmentIn) -> dict[str, object]:
    """恢复段级通告（演练复位用；正式流程也可重新 import）。"""
    return store.restore_segment(req.esi, req.vtep)


@app.get("/api/v1/withdrawals", tags=["withdrawal"])
def list_withdrawals() -> dict[str, object]:
    return store.list_withdrawals()


# --------------------------------------------------------------- next hops
@app.post("/api/v1/next-hops/query", tags=["next-hop"])
def query_next_hops(batch_req: BatchNextHopsIn) -> dict[str, object]:
    """按 (VNI, MAC) 批量查下一跳；整批共享同一生效状态与 state_version。"""
    assert batch_req.queries is not None
    pairs = [(q.vni, q.mac) for q in batch_req.queries]
    return store.batch_next_hops(pairs)


@app.get("/api/v1/next-hops", tags=["next-hop"])
def get_next_hop(
    vni: int = Query(..., ge=0, le=0xFFFFFF),
    mac: str = Query(...),
) -> dict[str, object]:
    from .norm import normalize_mac

    mac_n = normalize_mac(mac)
    result = store.batch_next_hops([(vni, mac_n)])
    return result["results"][0]  # type: ignore[index]


# --------------------------------------------------------------- proxy ARP
@app.post("/api/v1/proxy-arp/query", tags=["proxy-arp"])
def query_proxy_arp(batch_req: ProxyArpBatchIn) -> dict[str, object]:
    """按 (VNI, 目标 IPv4) 批量判定代理 ARP；整批共享同一生效状态与版本号。

    判定：同 VNI 内同一地址被多个 MAC 声明 -> 冲突泛洪；唯一声明且该 MAC
    有有效下一跳 -> 返回 MAC 与下一跳供代答；其余一律泛洪并给出原因。
    """
    assert batch_req.queries is not None
    pairs = [(q.vni, q.address) for q in batch_req.queries]
    return store.batch_proxy_arp(pairs)


@app.get("/api/v1/macs", tags=["next-hop"])
def list_macs(vni: Optional[int] = Query(default=None)) -> dict[str, object]:
    return store.list_macs(vni)


@app.get("/api/v1/vnis/summary", tags=["next-hop"])
def vni_summary() -> dict[str, object]:
    return store.vni_summary()
