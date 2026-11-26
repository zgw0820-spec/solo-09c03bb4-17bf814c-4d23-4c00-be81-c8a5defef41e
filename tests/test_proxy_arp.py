"""代理 ARP 代答判定 与 Type-2 IPv4 绑定语义的存储层测试。"""
from __future__ import annotations

import pytest

from app.models import ImportBatchIn
from app.store import ConflictError, EvpnStore

from .conftest import (
    ES1,
    ES2,
    LEAF1,
    LEAF2,
    IP_10100_1,
    IP_10100_2,
    IP_10200_1,
    IP_10300_1,
    IP_ES2_1,
    IP_UNKNOWN,
    MAC_10100_1,
    MAC_10100_2,
    MAC_10100_3,
    MAC_10200_1,
)


def _t2(vni: int, mac: str, esi: str, vtep: str = "leaf1", **kw):
    rec = {"vni": vni, "mac": mac, "esi": esi, "vtep": vtep}
    rec.update(kw)
    return rec


# ------------------------------------------------------------- seed bindings
def test_seed_loads_ipv4_bindings(seeded_store: EvpnStore):
    counts = seeded_store.meta()["counts"]
    # 8 条 Type-2 中 7 条携带 IPv4（MAC_10100_3 不带）
    assert counts["type2_mac"] == 8
    assert counts["ipv4_bindings"] == 7
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] == IP_10100_1
    assert seeded_store.macs[(10100, MAC_10100_3)]["ipv4"] is None


# ------------------------------------------------------------- proxy verdict
def test_proxy_reply_for_unique_claim_with_next_hop(seeded_store: EvpnStore):
    rep = seeded_store.batch_proxy_arp([(10100, IP_10100_1)])
    row = rep["results"][0]
    assert rep["snapshot_consistent"] is True
    assert row["action"] == "proxy_reply"
    assert row["proxy_reply"] is True
    assert row["reason_code"] == "ok"
    assert row["mac"] == MAC_10100_1
    assert row["esi"] == ES1
    assert row["claim_count"] == 1
    assert {h["address"] for h in row["next_hop_vteps"]} == {LEAF1, LEAF2}
    assert rep["proxy_reply_count"] == 1
    assert rep["flood_count"] == 0


def test_proxy_flood_when_no_binding(seeded_store: EvpnStore):
    row = seeded_store.batch_proxy_arp([(10100, IP_UNKNOWN)])["results"][0]
    assert row["action"] == "flood"
    assert row["proxy_reply"] is False
    assert row["reason_code"] == "no_binding"
    assert row["mac"] is None
    assert row["claim_count"] == 0
    assert row["next_hop_vteps"] == []


def test_proxy_flood_when_unique_claim_has_no_next_hop(seeded_store: EvpnStore):
    # VNI 10300 没有任何 VNI 级 Type-1，撤回前即无有效下一跳
    row = seeded_store.batch_proxy_arp([(10300, IP_10300_1)])["results"][0]
    assert row["action"] == "flood"
    assert row["reason_code"] == "no_valid_next_hop"
    assert row["mac"] == "02:00:00:00:03:01"
    assert row["next_hop_count"] == 0
    assert row["next_hop_vteps"] == []


def test_duplicate_mac_claim_is_conflict_even_if_only_one_reachable(
    seeded_store: EvpnStore,
):
    # MAC_10100_3 原本无 IPv4；让它也声明 IP_10100_1（与 MAC_10100_1 冲突）。
    # 两台 MAC 都在 ES1 且都可达，先验“都可达也判冲突”。
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_3, ES1, ipv4=IP_10100_1)]}
        )
    )
    row = seeded_store.batch_proxy_arp([(10100, IP_10100_1)])["results"][0]
    assert row["action"] == "flood"
    assert row["reason_code"] == "duplicate_mac_claims"
    assert row["claim_count"] == 2
    assert set(row["claim_macs"]) == {MAC_10100_1, MAC_10100_3}

    # 撤回 leaf1 的段级通告后，两条声明里只有 leaf2 侧仍可达，
    # 但地址冲突依旧 -> 仍然必须泛洪，不得代答。
    seeded_store.withdraw_segment(ES1, LEAF1)
    row2 = seeded_store.batch_proxy_arp([(10100, IP_10100_1)])["results"][0]
    assert row2["action"] == "flood"
    assert row2["reason_code"] == "duplicate_mac_claims"
    assert row2["proxy_reply"] is False


def test_conflict_resolves_after_duplicate_claim_moves_away(seeded_store: EvpnStore):
    # 制造冲突
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_3, ES1, ipv4=IP_10100_1)]}
        )
    )
    assert (
        seeded_store.batch_proxy_arp([(10100, IP_10100_1)])["results"][0]["reason_code"]
        == "duplicate_mac_claims"
    )
    # 把第二个声明改到另一个地址 -> 冲突解除，原地址恢复可代答
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_3, ES1, ipv4="10.1.1.30")]}
        )
    )
    rep = seeded_store.batch_proxy_arp([(10100, IP_10100_1), (10100, "10.1.1.30")])
    assert all(r["reason_code"] == "ok" for r in rep["results"])
    assert rep["proxy_reply_count"] == 2


def test_conflict_resolves_by_clearing_ipv4_with_null(seeded_store: EvpnStore):
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_3, ES1, ipv4=IP_10100_1)]}
        )
    )
    # 显式 null 清除 MAC_10100_3 的绑定
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_3, ES1, ipv4=None)]}
        )
    )
    row = seeded_store.batch_proxy_arp([(10100, IP_10100_1)])["results"][0]
    assert row["reason_code"] == "ok"
    assert row["mac"] == MAC_10100_1
    assert seeded_store.macs[(10100, MAC_10100_3)]["ipv4"] is None


def test_batch_proxy_arp_carries_single_version_and_mixes_vnis(
    seeded_store: EvpnStore,
):
    rep = seeded_store.batch_proxy_arp(
        [
            (10100, IP_10100_1),  # 代答
            (10100, IP_UNKNOWN),  # 无绑定泛洪
            (10300, IP_10300_1),  # 无下一跳泛洪
            (10100, IP_ES2_1),    # ES2 代答
        ]
    )
    assert rep["query_count"] == 4
    assert rep["proxy_reply_count"] == 2
    assert rep["flood_count"] == 2
    versions = {r["vni"] for r in rep["results"]}
    assert versions == {10100, 10300}
    codes = [r["reason_code"] for r in rep["results"]]
    assert codes == ["ok", "no_binding", "no_valid_next_hop", "ok"]


# ----------------------------------------------------- withdrawal interaction
def test_last_next_hop_withdrawal_turns_reply_into_flood(seeded_store: EvpnStore):
    # VNI 10200 只有 leaf1 一个合格 NH（leaf2 缺 VNI 级 Type-1）
    before = seeded_store.batch_proxy_arp([(10200, IP_10200_1)])["results"][0]
    assert before["action"] == "proxy_reply"
    assert [h["address"] for h in before["next_hop_vteps"]] == [LEAF1]

    seeded_store.withdraw_segment(ES1, LEAF1)
    after = seeded_store.batch_proxy_arp([(10200, IP_10200_1)])["results"][0]
    assert after["action"] == "flood"
    assert after["reason_code"] == "no_valid_next_hop"
    assert after["mac"] == MAC_10200_1
    # 绑定本身仍然保留（段级撤回不删 Type-2 / IPv4 绑定）
    assert seeded_store.ip_bindings[(10200, IP_10200_1)] == {MAC_10200_1}


def test_withdrawal_does_not_touch_ipv4_bindings(seeded_store: EvpnStore):
    before = dict(seeded_store.ip_bindings)
    seeded_store.withdraw_segment(ES1, LEAF1)
    assert seeded_store.ip_bindings == before


# ------------------------------------------------------------- merge semantics
def test_merge_omitted_ipv4_keeps_existing_binding(seeded_store: EvpnStore):
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_1, ES1, ipv4="10.1.1.99")]}
        )
    )
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] == "10.1.1.99"
    # 省略 ipv4：即便重新通告同一条 Type-2，旧绑定沿用
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_1, ES1)]}
        )
    )
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] == "10.1.1.99"


def test_merge_explicit_null_clears_binding(seeded_store: EvpnStore):
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] == IP_10100_1
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {"mode": "merge", "type2_mac": [_t2(10100, MAC_10100_1, ES1, ipv4=None)]}
        )
    )
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] is None
    assert (10100, IP_10100_1) not in seeded_store.ip_bindings


def test_merge_applies_in_import_order(seeded_store: EvpnStore):
    # 同批两条针对同一 MAC：先设地址 A，再改地址 B，最终应是 B（按导入顺序）
    batch = ImportBatchIn.model_validate(
        {
            "mode": "merge",
            "type2_mac": [
                _t2(10100, MAC_10100_3, ES1, ipv4="10.1.1.40"),
                _t2(10100, MAC_10100_3, ES1, ipv4="10.1.1.41"),
            ],
        }
    )
    seeded_store.import_batch(batch)
    assert seeded_store.macs[(10100, MAC_10100_3)]["ipv4"] == "10.1.1.41"
    assert (10100, "10.1.1.40") not in seeded_store.ip_bindings
    assert seeded_store.ip_bindings[(10100, "10.1.1.41")] == {MAC_10100_3}


def test_merge_omitted_field_on_unknown_mac_leaves_no_binding(seeded_store: EvpnStore):
    seeded_store.import_batch(
        ImportBatchIn.model_validate(
            {
                "mode": "merge",
                "type2_mac": [
                    _t2(10100, "02:00:00:00:09:09", ES1, ipv4=None)
                ],
            }
        )
    )
    assert seeded_store.macs[(10100, "02:00:00:00:09:09")]["ipv4"] is None


# ------------------------------------------------------------- replace mode
def test_replace_uses_only_new_table_bindings(seeded_store: EvpnStore):
    new_table = {
        "mode": "replace",
        "vteps": [{"id": "leaf1", "address": "198.51.100.11"}],
        "type1_ethernet_ad": [
            {"esi": ES1, "vtep": "leaf1", "level": "segment"},
            {"esi": ES1, "vtep": "leaf1", "level": "vni", "vni": 10100},
        ],
        "type2_mac": [
            # 新表不带 ipv4 -> 替换后该 MAC 无任何 IPv4 绑定
            _t2(10100, MAC_10100_1, ES1),
            _t2(10100, MAC_10100_2, ES1, ipv4="172.16.0.7"),
        ],
    }
    seeded_store.import_batch(ImportBatchIn.model_validate(new_table))
    assert seeded_store.macs[(10100, MAC_10100_1)]["ipv4"] is None
    assert seeded_store.macs[(10100, MAC_10100_2)]["ipv4"] == "172.16.0.7"
    # 旧表的绑定整体丢弃
    assert (10100, IP_10100_1) not in seeded_store.ip_bindings
    assert (10100, IP_10100_2) not in seeded_store.ip_bindings
    assert seeded_store.ip_bindings[(10100, "172.16.0.7")] == {MAC_10100_2}
    assert seeded_store.meta()["counts"]["ipv4_bindings"] == 1


def test_rejected_replace_keeps_old_bindings_and_decisions(seeded_store: EvpnStore):
    before_counts = dict(seeded_store.meta()["counts"])
    before_version = seeded_store.version
    bad = ImportBatchIn.model_validate(
        {
            "mode": "replace",
            "type2_mac": [
                _t2(10100, "02:00:00:00:09:01", ES1, ipv4="172.16.0.1"),
                _t2(10100, "02:00:00:00:09:01", ES2, ipv4="172.16.0.1"),
            ],
        }
    )
    with pytest.raises(ConflictError):
        seeded_store.import_batch(bad)

    # 拒收：版本不前进、旧绑定与旧代答判定原样保留
    assert seeded_store.version == before_version
    assert seeded_store.meta()["counts"] == before_counts
    row = seeded_store.batch_proxy_arp([(10100, IP_10100_1)])["results"][0]
    assert row["action"] == "proxy_reply"
    assert row["mac"] == MAC_10100_1


# ------------------------------------------------------------- no-scan proof
class _ForbiddenIpBindingTable(dict):
    """代理 ARP 判定禁止遍历绑定表（精确 get 放行，遍历一律失败）。"""

    def __iter__(self):
        raise AssertionError("代理 ARP 批查不允许遍历 IPv4 绑定表")

    def keys(self, *a, **k):
        raise AssertionError("代理 ARP 批查不允许扫描 keys()")

    def values(self, *a, **k):
        raise AssertionError("代理 ARP 批查不允许扫描 values()")

    def items(self, *a, **k):
        raise AssertionError("代理 ARP 批查不允许扫描 items()")


def test_proxy_arp_batch_does_not_scan_binding_table(seeded_store: EvpnStore):
    guard = _ForbiddenIpBindingTable()
    dict.update(guard, seeded_store.ip_bindings)
    seeded_store.ip_bindings = guard  # type: ignore[assignment]

    rep = seeded_store.batch_proxy_arp(
        [(10100, IP_10100_1), (10100, IP_UNKNOWN), (10200, IP_10200_1)]
    )
    assert [r["reason_code"] for r in rep["results"]] == [
        "ok",
        "no_binding",
        "ok",
    ]


class _FullyForbidden(dict):
    """撤回流程连 get 都不应触碰 IPv4 绑定表。"""

    def __iter__(self):
        raise AssertionError("撤回不允许遍历 IPv4 绑定表")

    def keys(self, *a, **k):
        raise AssertionError("撤回不允许扫描绑定表 keys()")

    def values(self, *a, **k):
        raise AssertionError("撤回不允许扫描绑定表 values()")

    def items(self, *a, **k):
        raise AssertionError("撤回不允许扫描绑定表 items()")

    def get(self, *a, **k):
        raise AssertionError("撤回不允许读取绑定表 get()")

    def __getitem__(self, key):
        raise AssertionError("撤回不允许索引绑定表")


def test_withdrawal_never_reads_ipv4_bindings(seeded_store: EvpnStore):
    guard = _FullyForbidden()
    dict.update(guard, seeded_store.ip_bindings)
    seeded_store.ip_bindings = guard  # type: ignore[assignment]

    rep = seeded_store.withdraw_segment(ES1, LEAF1)
    assert rep["changed"] is True
    # 重复撤回同样不碰绑定表
    again = seeded_store.withdraw_segment(ES1, LEAF1)
    assert again["changed"] is False
