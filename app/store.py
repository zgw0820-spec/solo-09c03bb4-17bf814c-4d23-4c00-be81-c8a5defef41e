"""EVPN 通告表与下一跳演算（单进程、内存态、线程安全）。

关键不变量
----------
1. 每个 ``(VNI, MAC)`` 的 Type-2 唯一给出一个归属 ESI；同一条 Type-2 最多
   携带一个终端 IPv4 地址（``ipv4``）。
2. MAC 的下一跳集合只取决于 ``(ESI, VNI)``：VTEP 必须同时持有
   - 该 ESI 的**段级** Type-1（per-ES），以及
   - 该 ESI 在该 VNI 的 **VNI 级** Type-1（per-EVI）。
   Type-2 的发布者身份不带来额外豁免，同段所有满足条件的 VTEP 都是
   all-active 下一跳。
3. 撤回某 VTEP 在某 ESI 的段级 Type-1 时，只维护/读取聚合索引与
   ``(VNI, ESI) -> MAC 计数``，**不遍历任何 MAC 明细，也不扫描 IPv4 绑定表**。
4. IPv4 绑定派生索引 ``ip_bindings: (vni, ipv4) -> set[mac]`` 只在
   导入/重置（提交阶段）时随明细重建；代理 ARP 批查只按目标地址做精确
   字典查找，不扫表。同一 VNI 内同一 IPv4 被多个 MAC 声明视为地址冲突，
   即使只有一个 MAC 当前可达，也不允许代答、必须泛洪。
5. merge 导入按原导入顺序逐条更新：省略 ``ipv4`` 沿用旧绑定，显式地址
   更新绑定，显式 ``null`` 清除绑定；replace 只采用新表绑定。任一校验
   失败整批拒收，旧表（含旧判定）原样保留。
6. 所有读写都在同一把 RLock 内完成；版本号在每次生效变更后单调 +1，
   整批查询在一个临界区内取同一版本，保证批内状态一致。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import norm
from .models import ImportBatchIn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ConflictError(Exception):
    """导入数据与现有不变量冲突（例如同一 MAC 在同一 VNI 归属两个 ESI）。"""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__(f"{len(errors)} 条冲突")


class NotFoundError(Exception):
    """操作目标不存在。"""


class EvpnStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._init_empty()

    # ------------------------------------------------------------------ state
    def _init_empty(self) -> None:
        # VTEP 注册表：address -> {address,id,name}
        self.vteps: dict[str, dict[str, Optional[str]]] = {}
        # 逻辑 id / name / IP（小写） -> 规范 IP
        self.aliases: dict[str, str] = {}

        # Type-1 记录，键分别为 (esi, vtep) 与 (esi, vni, vtep)
        self.seg_t1: dict[tuple[str, str], dict[str, Any]] = {}
        self.vni_t1: dict[tuple[str, int, str], dict[str, Any]] = {}

        # Type-2 MAC 明细：(vni, mac) -> {esi, origin_vtep, ipv4, ...}
        self.macs: dict[tuple[int, str], dict[str, Any]] = {}

        # ---- 派生索引（导入/重置时重建，撤回时增量维护） ----
        # (vni, esi) -> 归属该 ESI 的 MAC 数
        self.mac_count: dict[tuple[int, str], int] = {}
        # (esi, vni) -> 当前合格下一跳 VTEP 集合
        self.eligible: dict[tuple[str, int], set[str]] = {}
        # (vtep, esi) -> 该 VTEP 仍活跃的 VNI 级 Type-1 覆盖的 VNI
        self.vnis_for_vtep_esi: dict[tuple[str, str], set[int]] = {}
        # esi -> 出现过的 VNI（MAC 归属或 VNI 级 Type-1）
        self.vnis_by_esi: dict[str, set[int]] = {}
        # (vni, ipv4) -> 声明该地址的 MAC 集合（一个以上即地址冲突）
        self.ip_bindings: dict[tuple[int, str], set[str]] = {}

        self.withdrawals: list[dict[str, Any]] = []
        self.version: int = 0
        self.source: Optional[str] = None
        self.loaded_at: Optional[str] = None

    # ------------------------------------------------------------- vtep utils
    def _register_vtep(
        self,
        address: str,
        vid: Optional[str] = None,
        name: Optional[str] = None,
    ) -> str:
        addr = norm.normalize_ip(address)
        info = self.vteps.setdefault(
            addr, {"address": addr, "id": None, "name": None}
        )
        if vid:
            vid = vid.strip()
            info["id"] = vid
            self.aliases[vid.lower()] = addr
        if name:
            name = name.strip()
            info["name"] = name
            self.aliases[name.lower()] = addr
        self.aliases[addr.lower()] = addr
        return addr

    def _resolve_ref(self, ref: str, aliases: Optional[dict[str, str]] = None) -> str:
        """把 id/name/IP 解析成规范 IP。

        传入 aliases 时使用调用方准备好的（含同批待登记 VTEP）映射，
        否则用存储里的 self.aliases。
        """
        table = self.aliases if aliases is None else aliases
        key = str(ref).strip().lower()
        if key in table:
            return table[key]
        try:
            addr = norm.normalize_ip(key)
        except norm.NormalizeError as exc:
            raise NotFoundError(
                f"VTEP {ref!r} 既不是已登记的 id/名称，也不是合法 IP"
            ) from exc
        table[addr.lower()] = addr
        return addr

    def _brief(self, addr: str) -> dict[str, Any]:
        info = self.vteps.get(addr)
        if info and info.get("id"):
            return {
                "id": info["id"],
                "address": addr,
                **({"name": info["name"]} if info.get("name") else {}),
            }
        return {"address": addr}

    # ------------------------------------------------------------------ meta
    def current_version(self) -> int:
        with self._lock:
            return self.version

    def meta(self) -> dict[str, Any]:
        with self._lock:
            return {
                "service": "evpn-mac-break-drill",
                "state_version": self.version,
                "source": self.source,
                "loaded_at": self.loaded_at,
                "counts": {
                    "vteps": len(self.vteps),
                    "type1_segment": len(self.seg_t1),
                    "type1_vni": len(self.vni_t1),
                    "type2_mac": len(self.macs),
                    "ipv4_bindings": sum(len(macs) for macs in self.ip_bindings.values()),
                    "withdrawals": len(self.withdrawals),
                },
            }

    # ----------------------------------------------------------------- import
    def reset_empty(self) -> dict[str, Any]:
        with self._lock:
            self._init_empty()
            self.version = 1
            return self.meta()

    def load_seed_file(self, path: str | Path) -> dict[str, Any]:
        import json

        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return self.replace_with_dict(data)

    def replace_with_dict(self, data: dict[str, Any]) -> dict[str, Any]:
        batch = ImportBatchIn.model_validate(data)
        batch.mode = "replace"
        return self.import_batch(batch)

    def import_batch(self, batch: ImportBatchIn) -> dict[str, Any]:
        with self._lock:
            # 同批 vtep 别名先放进临时表，使通告里可以引用本批新 id
            pending_aliases = dict(self.aliases)
            for v in batch.vteps:
                addr = norm.normalize_ip(v.address)
                pending_aliases[addr.lower()] = addr
                if v.id:
                    pending_aliases[v.id.strip().lower()] = addr
                if v.name:
                    pending_aliases[v.name.strip().lower()] = addr

            # -------- 阶段 1：全量校验 + 冲突检测，不动任何状态 --------
            resolved_t1: list[tuple[Any, ...]] = []
            for r in batch.type1:
                addr = self._resolve_ref(r.vtep, pending_aliases)
                if r.level == "segment":
                    resolved_t1.append(("segment", r.esi, addr, r))
                else:
                    resolved_t1.append(("vni", r.esi, r.vni, addr, r))

            errors: list[dict[str, Any]] = []
            # 阶段 1 只做 ESI 不变量校验；IPv4 多 MAC 声明不是导入错误，
            # 而是保留为“地址冲突”状态，由代理 ARP 查询判泛洪。
            pending_mac_esi: dict[tuple[int, str], str] = {}
            # 提交用的 Type-2 明细（按原导入顺序），含 merge 后的有效 ipv4
            resolved_t2: list[tuple[int, str, str, str, Optional[str]]] = []
            for r in batch.type2:
                addr = self._resolve_ref(r.vtep, pending_aliases)
                key = (r.vni, r.mac)
                prior = pending_mac_esi.get(key)
                if prior is not None and prior != r.esi:
                    errors.append(
                        {
                            "vni": r.vni,
                            "mac": r.mac,
                            "reason": "同一批次中同一 (VNI, MAC) 出现多个 ESI",
                            "esi_values": sorted({prior, r.esi}),
                        }
                    )
                elif batch.mode == "merge":
                    old = self.macs.get(key)
                    if old is not None and old["esi"] != r.esi:
                        errors.append(
                            {
                                "vni": r.vni,
                                "mac": r.mac,
                                "reason": "与已导入 Type-2 冲突：(VNI, MAC) 必须唯一归属一个 ESI",
                                "existing_esi": old["esi"],
                                "incoming_esi": r.esi,
                            }
                        )
                pending_mac_esi.setdefault(key, r.esi)

                # 计算本条记录生效后的 IPv4 绑定
                if batch.mode == "replace":
                    # 整表替换只采用新表：未带 ipv4 即无绑定
                    effective_ipv4: Optional[str] = r.ipv4
                elif r.ipv4_field_present:
                    # merge：显式地址 -> 更新；显式 null -> 清除
                    effective_ipv4 = r.ipv4
                else:
                    # merge：省略 ipv4 -> 沿用旧绑定
                    old = self.macs.get(key)
                    effective_ipv4 = old.get("ipv4") if old is not None else None
                resolved_t2.append((r.vni, r.mac, r.esi, addr, effective_ipv4))

            if errors:
                raise ConflictError(errors)

            # -------- 阶段 2：提交 --------
            if batch.mode == "replace":
                self._init_empty()
                self.source = batch.source

            if batch.source:
                self.source = batch.source

            for v in batch.vteps:
                self._register_vtep(v.address, v.id, v.name)

            now = _now()
            seg_upserted = vni_upserted = 0
            for item in resolved_t1:
                if item[0] == "segment":
                    _, esi, addr, _r = item
                    key = (esi, addr)
                    rec = self.seg_t1.get(key)
                    if rec is None:
                        self.seg_t1[key] = {
                            "active": True,
                            "imported_at": now,
                        }
                        seg_upserted += 1
                    else:
                        # 再次看到该通告 = 重新通告，恢复生效
                        was_active = rec.get("active", False)
                        rec["active"] = True
                        rec["last_seen_at"] = now
                        if not was_active:
                            rec["reactivated_at"] = now
                        seg_upserted += 1
                else:
                    _, esi, vni, addr, _r = item
                    key = (esi, vni, addr)
                    rec = self.vni_t1.get(key)
                    if rec is None:
                        self.vni_t1[key] = {
                            "active": True,
                            "imported_at": now,
                        }
                        vni_upserted += 1
                    else:
                        was_active = rec.get("active", False)
                        rec["active"] = True
                        rec["last_seen_at"] = now
                        if not was_active:
                            rec["reactivated_at"] = now
                        vni_upserted += 1

            t2_upserted = t2_ipv4_set = t2_ipv4_cleared = 0
            for vni, mac, esi, addr, effective_ipv4 in resolved_t2:
                old_rec = self.macs.get((vni, mac))
                old_ipv4 = old_rec.get("ipv4") if old_rec is not None else None
                self.macs[(vni, mac)] = {
                    "esi": esi,
                    "origin_vtep": addr,
                    "ipv4": effective_ipv4,
                    "updated_at": now,
                }
                t2_upserted += 1
                if effective_ipv4 is not None and effective_ipv4 != old_ipv4:
                    t2_ipv4_set += 1
                if old_ipv4 is not None and effective_ipv4 is None:
                    t2_ipv4_cleared += 1

            self.loaded_at = now
            self.version += 1
            self._rebuild_derived()

            return {
                "mode": batch.mode,
                "source": self.source,
                "state_version": self.version,
                "received": {
                    "vteps": len(batch.vteps),
                    "type1_total": len(batch.type1),
                    "type1_segment": sum(
                        1 for x in batch.type1 if x.level == "segment"
                    ),
                    "type1_vni": sum(1 for x in batch.type1 if x.level == "vni"),
                    "type2_mac": len(batch.type2),
                },
                "upserted": {
                    "type1_segment": seg_upserted,
                    "type1_vni": vni_upserted,
                    "type2_mac": t2_upserted,
                    "ipv4_bindings_added_or_changed": t2_ipv4_set,
                    "ipv4_bindings_cleared": t2_ipv4_cleared,
                },
                "totals": self.meta()["counts"],
            }

    def _rebuild_derived(self) -> None:
        """从明细重建计数与合格下一跳索引（导入/重置时才允许做全量计算）。"""
        mac_count: dict[tuple[int, str], int] = {}
        vnis_by_esi: dict[str, set[int]] = {}
        ip_bindings: dict[tuple[int, str], set[str]] = {}
        for (vni, mac), mac_rec in self.macs.items():
            esi = mac_rec["esi"]
            ck = (vni, esi)
            mac_count[ck] = mac_count.get(ck, 0) + 1
            vnis_by_esi.setdefault(esi, set()).add(vni)
            ipv4 = mac_rec.get("ipv4")
            if ipv4:
                ip_bindings.setdefault((vni, ipv4), set()).add(mac)

        eligible: dict[tuple[str, int], set[str]] = {}
        vnis_for_vtep_esi: dict[tuple[str, str], set[int]] = {}
        for (esi, vni, addr), rec in self.vni_t1.items():
            if not rec.get("active"):
                continue
            vnis_for_vtep_esi.setdefault((addr, esi), set()).add(vni)
            vnis_by_esi.setdefault(esi, set()).add(vni)
            seg = self.seg_t1.get((esi, addr))
            if seg is not None and seg.get("active"):
                eligible.setdefault((esi, vni), set()).add(addr)

        self.mac_count = mac_count
        self.eligible = eligible
        self.vnis_for_vtep_esi = vnis_for_vtep_esi
        self.vnis_by_esi = vnis_by_esi
        self.ip_bindings = ip_bindings

    # ------------------------------------------------------------- withdrawal
    def _withdraw_scope_vnis(self, esi: str, addr: str) -> list[int]:
        return sorted(
            self.vnis_by_esi.get(esi, set())
            | self.vnis_for_vtep_esi.get((addr, esi), set())
        )

    def _impact_row(
        self, esi: str, vni: int, addr: str, remove: bool
    ) -> dict[str, Any]:
        """计算单个 VNI 的影响；remove=True 时同步把 addr 移出合格集合。

        只访问聚合索引/计数器，不访问 self.macs 明细。
        """
        elig = self.eligible.get((esi, vni))
        was_next_hop = elig is not None and addr in elig
        macs_total = self.mac_count.get((vni, esi), 0)

        lost = macs_total if (remove and was_next_hop) else 0

        if remove and was_next_hop:
            assert elig is not None
            elig.discard(addr)
        after = sorted(self.eligible.get((esi, vni), set()))

        became_broken = lost if lost > 0 and len(after) == 0 else 0
        return {
            "vni": vni,
            "macs_total_in_esi": macs_total,
            "vtep_was_next_hop": was_next_hop,
            "lost_next_hop_macs": lost,
            "now_without_next_hop_macs": became_broken,
            "next_hops_after": [self._brief(a) for a in after],
        }

    def withdraw_segment(
        self, esi_raw: str, vtep_ref: str, dry_run: bool = False
    ) -> dict[str, Any]:
        esi = norm.normalize_esi(esi_raw)
        with self._lock:
            addr = self._resolve_ref(vtep_ref)
            key = (esi, addr)
            rec = self.seg_t1.get(key)
            if rec is None:
                raise NotFoundError(
                    f"未找到 VTEP {vtep_ref}({addr}) 在 ESI {esi} 的段级 Type-1 通告"
                )

            scope = self._withdraw_scope_vnis(esi, addr)

            # 重复撤回：状态早已不是 active，零变化、零计数、版本不变
            if not rec.get("active"):
                rows = [
                    self._impact_row(esi, vni, addr, remove=False) for vni in scope
                ]
                for row in rows:
                    # 重复操作不产生新的损失
                    row["lost_next_hop_macs"] = 0
                    row["now_without_next_hop_macs"] = 0
                    row["vtep_was_next_hop"] = False
                return {
                    "kind": "segment_withdrawal",
                    "esi": esi,
                    "vtep": self._brief(addr),
                    "dry_run": False,
                    "changed": False,
                    "duplicate": True,
                    "message": "该段级通告此前已撤回，重复撤回不产生变化",
                    "state_version": self.version,
                    "totals": self._totals(rows),
                    "per_vni": rows,
                    "work": {"mac_records_scanned": 0},
                }

            if dry_run:
                rows = [
                    self._impact_row(esi, vni, addr, remove=False) for vni in scope
                ]
                # 演算“如果撤回”的损失，但不动 eligible
                for row, vni in zip(rows, scope):
                    if row["vtep_was_next_hop"]:
                        lost = row["macs_total_in_esi"]
                        after_without = [
                            h
                            for h in row["next_hops_after"]
                            if h["address"] != addr
                        ]
                        row["lost_next_hop_macs"] = lost
                        row["now_without_next_hop_macs"] = (
                            lost if lost > 0 and not after_without else 0
                        )
                        row["next_hops_if_withdrawn"] = after_without
                return {
                    "kind": "segment_withdrawal",
                    "esi": esi,
                    "vtep": self._brief(addr),
                    "dry_run": True,
                    "would_change": any(r["lost_next_hop_macs"] for r in rows),
                    "changed": False,
                    "duplicate": False,
                    "state_version": self.version,
                    "totals": self._totals(rows),
                    "per_vni": rows,
                    "work": {"mac_records_scanned": 0},
                }

            # 真正提交撤回：逐 VNI 维护 eligible，计数来自 mac_count
            rows = [self._impact_row(esi, vni, addr, remove=True) for vni in scope]

            now = _now()
            rec["active"] = False
            rec["withdrawn_at"] = now
            self.version += 1

            totals = self._totals(rows)
            audit = {
                "withdrawal_id": len(self.withdrawals) + 1,
                "kind": "segment",
                "esi": esi,
                "vtep": self._brief(addr),
                "withdrawn_at": now,
                "state_version": self.version,
                "totals": totals,
                "per_vni": rows,
            }
            self.withdrawals.append(audit)

            return {
                "kind": "segment_withdrawal",
                "esi": esi,
                "vtep": self._brief(addr),
                "dry_run": False,
                "changed": True,
                "duplicate": False,
                "state_version": self.version,
                "withdrawal_id": audit["withdrawal_id"],
                "withdrawn_at": now,
                "totals": totals,
                "per_vni": rows,
                "work": {"mac_records_scanned": 0},
            }

    @staticmethod
    def _totals(rows: list[dict[str, Any]]) -> dict[str, int]:
        lost = sum(r["lost_next_hop_macs"] for r in rows)
        broken = sum(r["now_without_next_hop_macs"] for r in rows)
        return {
            "vnis_in_scope": len(rows),
            "vnis_with_lost_macs": sum(1 for r in rows if r["lost_next_hop_macs"]),
            "lost_next_hop_macs": lost,
            "now_without_next_hop_macs": broken,
        }

    def restore_segment(self, esi_raw: str, vtep_ref: str) -> dict[str, Any]:
        """重新通告段级路由（便于反复演练）。"""
        esi = norm.normalize_esi(esi_raw)
        with self._lock:
            addr = self._resolve_ref(vtep_ref)
            key = (esi, addr)
            rec = self.seg_t1.get(key)
            if rec is None:
                raise NotFoundError(
                    f"未找到 VTEP {vtep_ref}({addr}) 在 ESI {esi} 的段级 Type-1 通告"
                )
            if rec.get("active"):
                return {
                    "changed": False,
                    "already_active": True,
                    "state_version": self.version,
                    "esi": esi,
                    "vtep": self._brief(addr),
                }

            rec["active"] = True
            rec["restored_at"] = _now()
            restored_rows = []
            for vni in sorted(self.vnis_for_vtep_esi.get((addr, esi), set())):
                if self.vni_t1.get((esi, vni, addr), {}).get("active"):
                    self.eligible.setdefault((esi, vni), set()).add(addr)
                count = self.mac_count.get((vni, esi), 0)
                restored_rows.append(
                    {
                        "vni": vni,
                        "macs_total_in_esi": count,
                        "next_hops_after": [
                            self._brief(a)
                            for a in sorted(self.eligible.get((esi, vni), set()))
                        ],
                    }
                )
            self.version += 1
            return {
                "changed": True,
                "state_version": self.version,
                "esi": esi,
                "vtep": self._brief(addr),
                "restored_vnis": restored_rows,
            }

    def list_withdrawals(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state_version": self.version,
                "count": len(self.withdrawals),
                "withdrawals": list(self.withdrawals),
            }

    # ---------------------------------------------------------------- queries
    def _next_hop_one(self, vni: int, mac: str) -> dict[str, Any]:
        """调用方必须持有 self._lock。"""
        t2 = self.macs.get((vni, mac))
        if t2 is None:
            return {
                "vni": vni,
                "mac": mac,
                "found": False,
                "status": "unknown_mac",
                "esi": None,
                "origin_vtep": None,
                "ipv4": None,
                "next_hop_count": 0,
                "next_hop_vteps": [],
            }
        esi = t2["esi"]
        hops = sorted(self.eligible.get((esi, vni), set()))
        if hops:
            status = "reachable"
        else:
            status = "no_next_hop"
        return {
            "vni": vni,
            "mac": mac,
            "found": True,
            "status": status,
            "esi": esi,
            "origin_vtep": self._brief(t2["origin_vtep"]),
            "ipv4": t2.get("ipv4"),
            "next_hop_count": len(hops),
            "next_hop_vteps": [self._brief(a) for a in hops],
        }

    def batch_next_hops(self, queries: list[tuple[int, str]]) -> dict[str, Any]:
        # 整个批次在同一临界区内完成：读同一版本、同一份 effective state
        with self._lock:
            version = self.version
            results = [self._next_hop_one(vni, mac) for vni, mac in queries]
            return {
                "state_version": version,
                "snapshot_consistent": True,
                "query_count": len(results),
                "results": results,
            }

    # ------------------------------------------------------------- proxy ARP
    # 判定原因码（稳定字符串，供脚本/测试匹配）
    PROXY_REASON_NO_BINDING = "no_binding"
    PROXY_REASON_CONFLICT = "duplicate_mac_claims"
    PROXY_REASON_NO_NEXT_HOP = "no_valid_next_hop"

    def _proxy_arp_one(self, vni: int, address: str) -> dict[str, Any]:
        """单个目标 IPv4 的代答判定；调用方必须持有 self._lock。

        只对 ``ip_bindings`` 做精确 key 查找，不遍历任何绑定/MAC 明细。
        判定口径：
        - 无任何 MAC 声明该 IPv4            -> 泛洪（无绑定）
        - 同 VNI 内 >=2 个 MAC 声明该 IPv4  -> 泛洪（地址冲突，哪怕只有一个可达）
        - 唯一声明 MAC 没有有效下一跳        -> 泛洪（无有效下一跳）
        - 唯一声明且存在合格下一跳           -> 代答，返回 MAC 与下一跳 VTEP
        """
        base: dict[str, Any] = {
            "vni": vni,
            "address": address,
            "action": "flood",
            "proxy_reply": False,
            "reason_code": None,
            "reason": None,
            "mac": None,
            "esi": None,
            "claim_count": 0,
            "claim_macs": [],
            "next_hop_count": 0,
            "next_hop_vteps": [],
        }
        claim_macs = sorted(self.ip_bindings.get((vni, address), set()))
        base["claim_count"] = len(claim_macs)
        base["claim_macs"] = claim_macs

        if not claim_macs:
            base["reason_code"] = self.PROXY_REASON_NO_BINDING
            base["reason"] = "该 VNI 内没有任何 Type-2 声明此 IPv4，无法代答，需泛洪"
            return base

        if len(claim_macs) > 1:
            base["reason_code"] = self.PROXY_REASON_CONFLICT
            base["reason"] = (
                "同一 VNI 内有多个 MAC 声明同一 IPv4（地址冲突），"
                "即使只有一个声明当前可达也不得代答，需泛洪"
            )
            return base

        mac = claim_macs[0]
        t2 = self.macs[(vni, mac)]
        esi = t2["esi"]
        base["mac"] = mac
        base["esi"] = esi
        hops = sorted(self.eligible.get((esi, vni), set()))
        base["next_hop_count"] = len(hops)
        base["next_hop_vteps"] = [self._brief(a) for a in hops]
        if not hops:
            base["reason_code"] = self.PROXY_REASON_NO_NEXT_HOP
            base["reason"] = (
                "唯一声明该 IPv4 的 MAC 当前没有有效下一跳（两级 Type-1 未同时生效），"
                "需泛洪"
            )
            return base

        base["action"] = "proxy_reply"
        base["proxy_reply"] = True
        base["reason_code"] = "ok"
        base["reason"] = "唯一 MAC 声明且存在有效下一跳，可代答"
        return base

    def batch_proxy_arp(self, queries: list[tuple[int, str]]) -> dict[str, Any]:
        """按 (VNI, 目标 IPv4) 整批代答判定；整批读同一生效状态与版本号。"""
        with self._lock:
            version = self.version
            results = [self._proxy_arp_one(vni, addr) for vni, addr in queries]
            return {
                "state_version": version,
                "snapshot_consistent": True,
                "query_count": len(results),
                "proxy_reply_count": sum(1 for r in results if r["proxy_reply"]),
                "flood_count": sum(1 for r in results if not r["proxy_reply"]),
                "results": results,
            }

    def list_macs(self, vni_filter: Optional[int] = None) -> dict[str, Any]:
        with self._lock:
            items = []
            for vni, mac in sorted(self.macs.keys()):
                if vni_filter is not None and vni != vni_filter:
                    continue
                item = self._next_hop_one(vni, mac)
                items.append(item)
            return {
                "state_version": self.version,
                "count": len(items),
                "macs": items,
            }

    def vni_summary(self) -> dict[str, Any]:
        with self._lock:
            all_vnis: set[int] = set()
            groups_by_vni: dict[int, list[dict[str, Any]]] = {}

            for (vni, esi), total in sorted(self.mac_count.items()):
                all_vnis.add(vni)
                hops = sorted(self.eligible.get((esi, vni), set()))
                groups_by_vni.setdefault(vni, []).append(
                    {
                        "esi": esi,
                        "macs": total,
                        "next_hop_count": len(hops),
                        "next_hop_vteps": [self._brief(a) for a in hops],
                        "without_next_hop_macs": 0 if hops else total,
                    }
                )

            # 只有 VNI 级 Type-1、还没有 MAC 的 VNI 也列出来
            for esi, vni, _addr in self.vni_t1.keys():
                all_vnis.add(vni)
                groups_by_vni.setdefault(vni, [])

            vnis = []
            for vni in sorted(all_vnis):
                groups = groups_by_vni.get(vni, [])
                macs_total = sum(g["macs"] for g in groups)
                broken = sum(g["without_next_hop_macs"] for g in groups)
                vnis.append(
                    {
                        "vni": vni,
                        "macs_total": macs_total,
                        "without_next_hop_macs": broken,
                        "esi_groups": len(groups),
                        "groups": groups,
                    }
                )
            return {"state_version": self.version, "vnis": vnis}
