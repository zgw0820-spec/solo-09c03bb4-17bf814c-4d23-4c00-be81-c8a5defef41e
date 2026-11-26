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
