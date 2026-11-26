from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app, store
from app.store import EvpnStore

SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "evpn_seed.json"

ES1 = "00:11:11:11:11:11:11:11:11:01"
ES2 = "00:22:22:22:22:22:22:22:22:02"
LEAF1 = "198.51.100.11"
LEAF2 = "198.51.100.12"
LEAF3 = "198.51.100.13"

MAC_10100_1 = "02:00:00:00:01:01"
MAC_10100_2 = "02:00:00:00:01:02"
MAC_10100_3 = "02:00:00:00:01:03"
MAC_10200_1 = "02:00:00:00:02:01"
MAC_10200_2 = "02:00:00:00:02:02"
MAC_10300_1 = "02:00:00:00:03:01"
MAC_ES2_1 = "02:00:00:00:04:01"
MAC_ES2_2 = "02:00:00:00:04:02"

# 种子 Type-2 携带的终端 IPv4（见 data/evpn_seed.json）
IP_10100_1 = "10.1.1.10"   # MAC_10100_1，ES1，NH=leaf1+leaf2
IP_10100_2 = "10.1.1.11"   # MAC_10100_2
IP_10200_1 = "10.2.2.10"   # MAC_10200_1，仅 leaf1 一个 NH
IP_10200_2 = "10.2.2.99"   # MAC_10200_2，仅 leaf1 一个 NH
IP_10300_1 = "10.3.3.10"   # MAC_10300_1，撤回前就没有 NH
IP_ES2_1 = "10.1.1.20"     # MAC_ES2_1
IP_ES2_2 = "10.1.1.21"     # MAC_ES2_2
IP_UNKNOWN = "10.99.99.99"  # 种子里无任何声明


@pytest.fixture
def seeded_store() -> EvpnStore:
    s = EvpnStore()
    s.load_seed_file(SEED_PATH)
    return s


@pytest.fixture
def client() -> TestClient:
    # 每个用例前把全局单例恢复成种子数据
    store.load_seed_file(SEED_PATH)
    with TestClient(app) as c:
        yield c
