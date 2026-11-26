from __future__ import annotations

from .conftest import ES1, LEAF1, MAC_10100_1, MAC_10200_1


def test_health_and_root(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    assert client.get("/").status_code == 200


def test_meta_reports_seed_counts(client):
    r = client.get("/api/v1/meta")
    assert r.status_code == 200
    assert r.json()["counts"]["type2_mac"] == 8


def test_get_single_next_hop_accepts_alt_mac_format(client):
    r = client.get("/api/v1/next-hops", params={"vni": 10100, "mac": "0200.0000.0101"})
    assert r.status_code == 200
    body = r.json()
    assert body["mac"] == MAC_10100_1
    assert body["next_hop_count"] == 2


def test_full_http_drill_before_withdraw_repeat(client):
    # ---- 撤回前整批 ----
    before = client.post(
        "/api/v1/next-hops/query",
        json={
            "queries": [
                {"vni": 10100, "mac": "02:00:00:00:01:01"},
                {"vni": 10100, "mac": "02-00-00-00-01-02"},
                {"vni": 10200, "mac": "02:00:00:00:02:01"},
            ]
        },
    )
    assert before.status_code == 200
    b = before.json()
    assert b["state_version"] == 1
    assert b["snapshot_consistent"] is True
    counts = [r["next_hop_count"] for r in b["results"]]
    assert counts == [2, 2, 1]

    # vni + macs 简写形式
    shorthand = client.post(
        "/api/v1/next-hops/query",
        json={"vni": 10100, "macs": ["02:00:00:00:01:01", "02:00:00:00:01:03"]},
    )
    assert shorthand.status_code == 200
    assert shorthand.json()["query_count"] == 2

    # ---- 撤回 ----
    w = client.post(
        "/api/v1/withdrawals/segment", json={"esi": ES1, "vtep": "leaf1"}
    )
    assert w.status_code == 200
    wb = w.json()
    assert wb["changed"] is True
    assert wb["totals"]["lost_next_hop_macs"] == 5
    assert wb["totals"]["now_without_next_hop_macs"] == 2

    # ---- 撤回后同一批 ----
    after = client.post(
        "/api/v1/next-hops/query",
        json={
            "queries": [
                {"vni": 10100, "mac": "02:00:00:00:01:01"},
                {"vni": 10100, "mac": "02:00:00:00:01:02"},
                {"vni": 10200, "mac": "02:00:00:00:02:01"},
            ]
        },
    ).json()
    assert after["state_version"] == 2
    assert [r["next_hop_count"] for r in after["results"]] == [1, 1, 0]
    assert after["results"][2]["status"] == "no_next_hop"

    # ---- 重复撤回：零变化 ----
    repeat = client.post(
        "/api/v1/withdrawals/segment", json={"esi": ES1, "vtep": LEAF1}
    ).json()
    assert repeat["changed"] is False
    assert repeat["duplicate"] is True
    assert repeat["totals"]["lost_next_hop_macs"] == 0
    assert repeat["state_version"] == 2

    # ---- 审计只有一次 ----
    audits = client.get("/api/v1/withdrawals").json()
    assert audits["count"] == 1


def test_dry_run_does_not_mutate(client):
    r = client.post(
        "/api/v1/withdrawals/segment",
        json={"esi": ES1, "vtep": "leaf1", "dry_run": True},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True
    assert body["totals"]["lost_next_hop_macs"] == 5
    assert body["state_version"] == 1

    q = client.get("/api/v1/next-hops", params={"vni": 10200, "mac": MAC_10200_1})
    assert q.json()["next_hop_count"] == 1


def test_unknown_withdrawal_returns_404(client):
    r = client.post(
        "/api/v1/withdrawals/segment",
        json={"esi": "00:22:22:22:22:22:22:22:22:02", "vtep": "leaf1"},
    )
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


def test_conflicting_type2_import_is_409_and_atomic(client):
    before = client.get("/api/v1/meta").json()["state_version"]
    r = client.post(
        "/api/v1/advertisements/import",
        json={
            "mode": "merge",
            "type2_mac": [
                {
                    "vni": 10100,
                    "mac": "02:00:00:00:01:01",
                    "esi": "00:99:99:99:99:99:99:99:99:99",
                    "vtep": "leaf3",
                }
            ],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "evpn_conflict"

    # 状态没有推进，原归属不变
    assert client.get("/api/v1/meta").json()["state_version"] == before
    hop = client.get(
        "/api/v1/next-hops", params={"vni": 10100, "mac": MAC_10100_1}
    ).json()
    assert hop["esi"] == ES1


def test_empty_batch_query_rejected_422(client):
    r = client.post("/api/v1/next-hops/query", json={"queries": []})
    assert r.status_code == 422


def test_reset_endpoint_restores_before_state(client):
    client.post(
        "/api/v1/withdrawals/segment", json={"esi": ES1, "vtep": "leaf1"}
    )
    r = client.post("/api/v1/admin/reset?seed=default")
    assert r.status_code == 200
    assert r.json()["state_version"] == 1
    hop = client.get(
        "/api/v1/next-hops", params={"vni": 10200, "mac": MAC_10200_1}
    ).json()
    assert hop["next_hop_count"] == 1
