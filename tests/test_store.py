from __future__ import annotations

import threading

import pytest

from app.norm import normalize_esi, normalize_ipv4, normalize_mac
from app.store import NotFoundError

from .conftest import (
    ES1,
    ES2,
    LEAF1,
    LEAF2,
    LEAF3,
    MAC_10100_1,
    MAC_10100_2,
    MAC_10100_3,
    MAC_10200_1,
    MAC_10200_2,
    MAC_10300_1,
    MAC_ES2_1,
)


def _hops(seeded_store, vni: int, mac: str) -> set[str]:
    rep = seeded_store.batch_next_hops([(vni, mac)])
    return {h["address"] for h in rep["results"][0]["next_hop_vteps"]}


# ------------------------------------------------------------ normalization
def test_normalize_mac_variants():
    canonical = "aa:bb:cc:dd:ee:ff"
    assert normalize_mac("AABB.CCDD.EEFF") == canonical
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == canonical
    assert normalize_mac("aabbccddeeff") == canonical
    assert normalize_mac(" AA:BB:CC:DD:EE:FF ") == canonical
    with pytest.raises(ValueError):
        normalize_mac("not-a-mac")


def test_normalize_esi_variants():
    esi = "00:11:11:11:11:11:11:11:11:01"
    assert normalize_esi("00111111111111111101") == esi
    assert normalize_esi("00-11-11-11-11-11-11-11-11-01") == esi
    with pytest.raises(ValueError):
        normalize_esi("00:11")


def test_normalize_ipv4_strict_v4_only():
    assert normalize_ipv4("10.0.0.1") == "10.0.0.1"
    assert normalize_ipv4("  192.168.1.10  ") == "192.168.1.10"
    for bad in ("not-an-ip", "10.0.0", "10.0.0.256", "2001:db8::1", "10.00.0.1"):
        with pytest.raises(ValueError):
            normalize_ipv4(bad)


# ------------------------------------------------------------ baseline NH
def test_seed_counts(seeded_store):
    meta = seeded_store.meta()["counts"]
    assert meta["vteps"] == 3
    assert meta["type1_segment"] == 4
    assert meta["type1_vni"] == 5
    assert meta["type2_mac"] == 8
    assert seeded_store.version == 1


def test_all_active_next_hops_include_peer_originator_rule(seeded_store):
    # MAC_10100_2 的 Type-2 由 leaf2 发布，但 leaf1 同样是下一跳；
    # 反过来即使某 MAC 由 leaf1 发布，leaf2 也在集合中。
    for mac in (MAC_10100_1, MAC_10100_2, MAC_10100_3):
        assert _hops(seeded_store, 10100, mac) == {LEAF1, LEAF2}


def test_both_type1_levels_required(seeded_store):
    # leaf2 有 ES1 段级通告，但缺 VNI 10200 的 VNI 级 Type-1 -> 不是 NH
    for mac in (MAC_10200_1, MAC_10200_2):
        assert _hops(seeded_store, 10200, mac) == {LEAF1}


def test_vni_without_any_vni_type1_already_broken(seeded_store):
    # 10300 没有任何 VNI 级 Type-1，撤回前就已经没有下一跳
    assert _hops(seeded_store, 10300, MAC_10300_1) == set()


def test_other_esi_has_independent_next_hops(seeded_store):
    assert _hops(seeded_store, 10100, MAC_ES2_1) == {LEAF2, LEAF3}


# ------------------------------------------------------------ withdrawal
def test_withdraw_segment_reports_per_vni_impact(seeded_store):
    rep = seeded_store.withdraw_segment(ES1, "leaf1")

    assert rep["changed"] is True
    assert rep["duplicate"] is False
    assert rep["state_version"] == 2
    totals = rep["totals"]
    assert totals["lost_next_hop_macs"] == 5
    assert totals["now_without_next_hop_macs"] == 2
    assert totals["vnis_with_lost_macs"] == 2

    rows = {r["vni"]: r for r in rep["per_vni"]}
    assert set(rows) == {10100, 10200, 10300}

    assert rows[10100]["macs_total_in_esi"] == 3
    assert rows[10100]["lost_next_hop_macs"] == 3
    assert rows[10100]["now_without_next_hop_macs"] == 0
    assert [h["address"] for h in rows[10100]["next_hops_after"]] == [LEAF2]

    assert rows[10200]["lost_next_hop_macs"] == 2
    assert rows[10200]["now_without_next_hop_macs"] == 2
    assert rows[10200]["next_hops_after"] == []

    # 本来就已断的 10300 不计入“本次新失去下一跳”
    assert rows[10300]["lost_next_hop_macs"] == 0
    assert rows[10300]["now_without_next_hop_macs"] == 0


def test_type2_routes_are_retained_after_withdrawal(seeded_store):
    seeded_store.withdraw_segment(ES1, LEAF1)
    rep = seeded_store.batch_next_hops([(10200, MAC_10200_1)])
    item = rep["results"][0]
    assert item["found"] is True
    assert item["esi"] == ES1
    assert item["origin_vtep"]["address"] == LEAF1
    assert item["status"] == "no_next_hop"
    assert item["next_hop_vteps"] == []


def test_other_esi_unaffected_by_withdrawal(seeded_store):
    seeded_store.withdraw_segment(ES1, LEAF1)
    assert _hops(seeded_store, 10100, MAC_ES2_1) == {LEAF2, LEAF3}


def test_repeat_withdrawal_is_zero_change_and_keeps_version(seeded_store):
    first = seeded_store.withdraw_segment(ES1, LEAF1)
    version_after_first = first["state_version"]

    second = seeded_store.withdraw_segment(ES1, LEAF1)
    assert second["changed"] is False
    assert second["duplicate"] is True
    assert second["state_version"] == version_after_first
    assert second["totals"]["lost_next_hop_macs"] == 0
    assert second["totals"]["now_without_next_hop_macs"] == 0
    assert all(r["lost_next_hop_macs"] == 0 for r in second["per_vni"])
    assert seeded_store.version == version_after_first

    # 审计里只应留下一次真实撤回
    assert len(seeded_store.withdrawals) == 1


def test_withdraw_unknown_segment_404(seeded_store):
    with pytest.raises(NotFoundError):
        seeded_store.withdraw_segment(ES2, LEAF1)  # leaf1 在 ES2 没有段级通告


def test_restore_makes_drill_repeatable(seeded_store):
    seeded_store.withdraw_segment(ES1, LEAF1)
    assert _hops(seeded_store, 10200, MAC_10200_1) == set()

    rep = seeded_store.restore_segment(ES1, "leaf1")
    assert rep["changed"] is True
    assert _hops(seeded_store, 10100, MAC_10100_1) == {LEAF1, LEAF2}
    assert _hops(seeded_store, 10200, MAC_10200_1) == {LEAF1}

    again = seeded_store.restore_segment(ES1, "leaf1")
    assert again["changed"] is False


# ------------------------------------------------- no MAC-detail scan proof
class _ForbiddenMacTable(dict):
    """任何对 MAC 明细表的读取/遍历都让测试失败。"""

    def __iter__(self):
        raise AssertionError("撤回过程不允许遍历 MAC 明细 (__iter__)")

    def keys(self, *a, **k):
        raise AssertionError("撤回过程不允许扫描 MAC 明细 keys()")

    def values(self, *a, **k):
        raise AssertionError("撤回过程不允许扫描 MAC 明细 values()")

    def items(self, *a, **k):
        raise AssertionError("撤回过程不允许扫描 MAC 明细 items()")

    def get(self, *a, **k):
        raise AssertionError("撤回过程不允许读取 MAC 明细 get()")

    def __getitem__(self, key):
        raise AssertionError("撤回过程不允许读取 MAC 明细条目")


def test_withdrawal_does_not_scan_mac_details(seeded_store):
    guard = _ForbiddenMacTable()
    dict.update(guard, seeded_store.macs)
    seeded_store.macs = guard  # type: ignore[assignment]

    rep = seeded_store.withdraw_segment(ES1, LEAF1)
    assert rep["totals"]["lost_next_hop_macs"] == 5
    assert rep["work"]["mac_records_scanned"] == 0
    # 重复撤回同样不碰 MAC 明细
    again = seeded_store.withdraw_segment(ES1, LEAF1)
    assert again["changed"] is False


def test_withdrawal_performance_independent_of_mac_count(seeded_store):
    # 灌入 20000 个归属 ES1/10100 的额外 MAC（只加计数与明细）
    seeded_store.import_batch(
        _bulk_batch(20000)
    )
    guard = _ForbiddenMacTable()
    dict.update(guard, seeded_store.macs)
    seeded_store.macs = guard  # type: ignore[assignment]

    rep = seeded_store.withdraw_segment(ES1, LEAF1)
    # 3 个种子 MAC + 20000 个灌入 MAC 全部少一个 NH，但仍有 leaf2
    row_10100 = next(r for r in rep["per_vni"] if r["vni"] == 10100)
    assert row_10100["lost_next_hop_macs"] == 20003
    assert row_10100["now_without_next_hop_macs"] == 0


def _bulk_batch(n: int):
    from app.models import ImportBatchIn

    macs = [
        {
            "vni": 10100,
            "mac": f"02:99:{(i >> 16) & 255:02x}:{(i >> 8) & 255:02x}:{i & 255:02x}:01",
            "esi": ES1,
            "vtep": "leaf1",
        }
        for i in range(n)
    ]
    return ImportBatchIn.model_validate(
        {"mode": "merge", "type2_mac": macs}
    )


# ------------------------------------------------------- snapshot / batch
def test_batch_carries_single_version(seeded_store):
    qs = [(10100, MAC_10100_1), (10100, MAC_10100_2), (10200, MAC_10200_1)]
    rep = seeded_store.batch_next_hops(qs)
    assert rep["query_count"] == 3
    assert rep["snapshot_consistent"] is True
    assert len({r["vni"] for r in rep["results"]}) >= 1


def test_batch_snapshot_cross_vni_invariant_under_concurrency(seeded_store):
    """撤回/恢复并发进行时，每个批次内部必须像在同一状态上算出。

    leaf1 的段级状态是全局的：它在 10100 与 10200 的成员资格必须同时
    存在或同时消失（leaf1 在两个 VNI 都有 VNI 级 Type-1）。如果批次
    中途被撤回插入，就会出现跨 VNI 自相矛盾的结果。
    """
    queries = [
        (10100, MAC_10100_1),
        (10100, MAC_10100_2),
        (10200, MAC_10200_1),
        (10200, MAC_10200_2),
    ]
    errors: list[BaseException] = []
    stop = threading.Event()

    def mutator():
        try:
            for _ in range(400):
                seeded_store.withdraw_segment(ES1, LEAF1)
                seeded_store.restore_segment(ES1, LEAF1)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def querier():
        try:
            while not stop.is_set():
                rep = seeded_store.batch_next_hops(queries)
                results = rep["results"]
                in_10100 = {
                    h["address"]
                    for r in results
                    if r["vni"] == 10100
                    for h in r["next_hop_vteps"]
                }
                in_10200 = {
                    h["address"]
                    for r in results
                    if r["vni"] == 10200
                    for h in r["next_hop_vteps"]
                }
                # leaf2 在 10100 永远合格（段级 + VNI 级都在）
                assert LEAF2 in in_10100
                # leaf2 在 10200 永远不合格（缺 VNI 级 Type-1）
                assert LEAF2 not in in_10200
                # 关键快照不变量：leaf1 跨两个 VNI 同生共死
                assert (LEAF1 in in_10100) == (LEAF1 in in_10200)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            stop.set()

    t_mut = threading.Thread(target=mutator)
    t_q = threading.Thread(target=querier)
    t_mut.start()
    t_q.start()
    t_mut.join(timeout=20)
    stop.set()
    t_q.join(timeout=5)

    assert not t_mut.is_alive(), "mutator 超时"
    assert not errors, f"并发快照不变量被破坏: {errors!r}"
