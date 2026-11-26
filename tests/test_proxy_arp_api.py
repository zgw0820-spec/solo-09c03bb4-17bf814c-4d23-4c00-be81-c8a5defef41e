"""代理 ARP API 与 Type-2 IPv4 导入的 HTTP 层测试。"""
from __future__ import annotations

from .conftest import (
    ES1,
    ES2,
    IP_10100_1,
    IP_10200_1,
    IP_10300_1,
    IP_UNKNOWN,
    LEAF1,
    MAC_10100_1,
    MAC_10100_3,
)

PROXY_PATH = "/api/v1/proxy-arp/query"
IMPORT_PATH = "/api/v1/advertisements/import"


def test_proxy_arp_batch_happy_path_and_flood_reasons(client):
    r = client.post(
        PROXY_PATH,
        json={
            "queries": [
                {"vni": 10100, "address": IP_10100_1},
                {"vni": 10100, "address": IP_UNKNOWN},
                {"vni": 10300, "address": IP_10300_1},
            ]
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["snapshot_consistent"] is True
    assert body["query_count"] == 3
    assert body["proxy_reply_count"] == 1
    assert body["flood_count"] == 2

    first, unknown, broken = body["results"]
    assert first["action"] == "proxy_reply"
    assert first["mac"] == MAC_10100_1
    assert first["reason_code"] == "ok"
    assert len(first["next_hop_vteps"]) == 2

    assert unknown["action"] == "flood"
    assert unknown["reason_code"] == "no_binding"
    assert unknown["reason"]  # 必须带人类可读原因

    assert broken["action"] == "flood"
    assert broken["reason_code"] == "no_valid_next_hop"


def test_proxy_arp_accepts_vni_addresses_shorthand_and_aliases(client):
    r = client.post(
        PROXY_PATH,
        json={"vni": 10100, "ips": [IP_10100_1, IP_UNKNOWN]},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["query_count"] == 2
    assert [row["address"] for row in body["results"]] == [IP_10100_1, IP_UNKNOWN]

    # 单项也接受 ip / target 等别名
    r2 = client.post(PROXY_PATH, json={"queries": [{"vni": 10100, "ip": IP_10100_1}]})
    assert r2.status_code == 200
    assert r2.json()["results"][0]["proxy_reply"] is True


def test_proxy_arp_conflict_then_resolve_over_http(client):
    # 1) 让 MAC_10100_3 也声明同一地址 -> 冲突泛洪
    conflict = client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {
                    "vni": 10100,
                    "mac": MAC_10100_3,
                    "esi": ES1,
                    "vtep": "leaf1",
                    "ipv4": IP_10100_1,
                }
            ],
        },
    )
    assert conflict.status_code == 200
    row = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": IP_10100_1}]}
    ).json()["results"][0]
    assert row["reason_code"] == "duplicate_mac_claims"
    assert row["action"] == "flood"
    assert row["claim_count"] == 2

    # 2) 把抢占声明改到新地址 -> 冲突解除，恢复代答
    resolved = client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {
                    "vni": 10100,
                    "mac": MAC_10100_3,
                    "esi": ES1,
                    "vtep": "leaf1",
                    "ipv4": "10.1.1.30",
                }
            ],
        },
    )
    assert resolved.status_code == 200
    body = client.post(
        PROXY_PATH,
        json={"queries": [
            {"vni": 10100, "address": IP_10100_1},
            {"vni": 10100, "address": "10.1.1.30"},
        ]},
    ).json()
    assert all(r["reason_code"] == "ok" for r in body["results"])
    assert body["proxy_reply_count"] == 2


def test_proxy_arp_last_next_hop_withdrawal_over_http(client):
    # 10200 仅 leaf1 一个下一跳
    ok = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10200, "address": IP_10200_1}]}
    ).json()["results"][0]
    assert ok["action"] == "proxy_reply"

    w = client.post(
        "/api/v1/withdrawals/segment", json={"esi": ES1, "vtep": LEAF1}
    )
    assert w.status_code == 200

    flooded = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10200, "address": IP_10200_1}]}
    ).json()["results"][0]
    assert flooded["action"] == "flood"
    assert flooded["reason_code"] == "no_valid_next_hop"
    assert flooded["next_hop_count"] == 0


def test_merge_omit_keep_and_null_clear_over_http(client):
    # 先改成新地址
    client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {"vni": 10100, "mac": MAC_10100_1, "esi": ES1,
                 "vtep": "leaf1", "ipv4": "10.1.1.77"}
            ],
        },
    )
    # 省略 ipv4 重新通告 -> 沿用 10.1.1.77
    client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {"vni": 10100, "mac": MAC_10100_1, "esi": ES1, "vtep": "leaf1"}
            ],
        },
    )
    row = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": "10.1.1.77"}]}
    ).json()["results"][0]
    assert row["proxy_reply"] is True

    # 显式 null 清除
    client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {"vni": 10100, "mac": MAC_10100_1, "esi": ES1,
                 "vtep": "leaf1", "ipv4": None}
            ],
        },
    )
    row = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": "10.1.1.77"}]}
    ).json()["results"][0]
    assert row["reason_code"] == "no_binding"


def test_proxy_arp_rejects_bad_ipv4_and_empty_batch_422(client):
    bad = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": "not-an-ip"}]}
    )
    assert bad.status_code == 422

    v6 = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": "2001:db8::1"}]}
    )
    assert v6.status_code == 422

    empty = client.post(PROXY_PATH, json={"queries": []})
    assert empty.status_code == 422


def test_type2_ipv4_alias_names_and_normalization(client):
    # ip 别名 + 首尾空白应被归一（前导零 IPv4 按歧义地址显式拒收，见 422 用例）
    r = client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {"vni": 10100, "mac": MAC_10100_3, "esi": ES1,
                 "vtep": "leaf1", "ip": "  10.0.1.5  "}
            ],
        },
    )
    assert r.status_code == 200
    row = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": "10.0.1.5"}]}
    ).json()["results"][0]
    assert row["proxy_reply"] is True
    assert row["mac"] == MAC_10100_3

    # 前导零 IPv4 属于歧义写法，导入侧同样 422
    leading_zero = client.post(
        IMPORT_PATH,
        json={
            "mode": "merge",
            "type2_mac": [
                {"vni": 10100, "mac": MAC_10100_3, "esi": ES1,
                 "vtep": "leaf1", "ipv4": "10.00.1.5"}
            ],
        },
    )
    assert leading_zero.status_code == 422


def test_rejected_replace_keeps_old_proxy_decision(client):
    before = client.get("/api/v1/meta").json()
    bad = client.post(
        IMPORT_PATH,
        json={
            "mode": "replace",
            "type2_mac": [
                {"vni": 10100, "mac": "02:00:00:00:09:01", "esi": ES1,
                 "vtep": "leaf1", "ipv4": "172.16.0.1"},
                {"vni": 10100, "mac": "02:00:00:00:09:01", "esi": ES2,
                 "vtep": "leaf1", "ipv4": "172.16.0.1"},
            ],
        },
    )
    assert bad.status_code == 409
    assert client.get("/api/v1/meta").json()["state_version"] == before["state_version"]

    row = client.post(
        PROXY_PATH, json={"queries": [{"vni": 10100, "address": IP_10100_1}]}
    ).json()["results"][0]
    assert row["proxy_reply"] is True
    assert row["mac"] == MAC_10100_1
