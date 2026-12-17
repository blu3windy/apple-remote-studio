from __future__ import annotations

import concurrent.futures
import json
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from config import APP_DIR, DATA_DIR

FLEET_PATH = DATA_DIR / "fleet.json"
FLEET_EXAMPLE_PATH = APP_DIR / "fleet.example.json"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class FleetNode:
    id: str
    name: str
    bridge_url: str
    profile: str = "auto"  # "auto" | "ipad" | "iphone" | "iphone_se"
    ssh_tunnel_host: str = ""
    tunnel_local_port: int = 18765
    tags: list[str] = field(default_factory=list)
    enabled: bool = True

    def normalized_url(self) -> str:
        return (self.bridge_url or "").strip().rstrip("/")


DEFAULT_FLEET: list[dict] = [
    {
        "id": "local-device",
        "name": "Local Device",
        "bridge_url": "http://127.0.0.1:18765",
        "profile": "auto",
        "ssh_tunnel_host": "",
        "tunnel_local_port": 18765,
        "tags": ["Local"],
        "enabled": True,
    },
]


def _parse_nodes(raw_list: list[dict]) -> list[FleetNode]:
    nodes: list[FleetNode] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("id", "")).strip()
        url = str(item.get("bridge_url", "")).strip().rstrip("/")
        if not nid or not url or nid in seen:
            continue
        seen.add(nid)
        valid = {k: v for k, v in item.items() if k in FleetNode.__dataclass_fields__}
        valid["id"] = nid
        valid["bridge_url"] = url
        if not valid.get("name"):
            valid["name"] = nid
        if not isinstance(valid.get("tags"), list):
            valid["tags"] = []
        nodes.append(FleetNode(**valid))
    return nodes


def load_fleet() -> list[FleetNode]:
    if not FLEET_PATH.exists():
        if FLEET_EXAMPLE_PATH.exists():
            try:
                raw = json.loads(FLEET_EXAMPLE_PATH.read_text(encoding="utf-8"))
                nodes = _parse_nodes(raw if isinstance(raw, list) else raw.get("nodes", []))
                if nodes:
                    save_fleet(nodes)
                    return nodes
            except Exception:
                pass
        nodes = _parse_nodes(DEFAULT_FLEET)
        save_fleet(nodes)
        return nodes
    try:
        raw = json.loads(FLEET_PATH.read_text(encoding="utf-8"))
        nodes = _parse_nodes(raw if isinstance(raw, list) else raw.get("nodes", []))
        return nodes if nodes else _parse_nodes(DEFAULT_FLEET)
    except Exception:
        return _parse_nodes(DEFAULT_FLEET)


def save_fleet(nodes: list[FleetNode]) -> None:
    FLEET_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = [asdict(n) for n in nodes]
    FLEET_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def upsert_node(node: FleetNode) -> list[FleetNode]:
    nodes = load_fleet()
    replaced = False
    for i, existing in enumerate(nodes):
        if existing.id.lower() == node.id.lower():
            nodes[i] = node
            replaced = True
            break
    if not replaced:
        nodes.append(node)
    save_fleet(nodes)
    return nodes


def remove_node(node_id: str) -> list[FleetNode]:
    nodes = [n for n in load_fleet() if n.id.lower() != node_id.lower()]
    save_fleet(nodes)
    return nodes


def find_node(query: str) -> FleetNode | None:
    q = (query or "").strip().lower()
    if not q:
        return None
    nodes = load_fleet()
    for n in nodes:
        if n.id.lower() == q:
            return n
    # Convenient aliases: "ipad" -> first ipad node, "iphone" -> first iphone node
    for n in nodes:
        if n.profile.lower() == q or q in n.id.lower() or q in n.name.lower():
            return n
    return None


def http_json_node(method: str, url: str, body: dict | None = None, timeout: float = 4.0) -> tuple[bool, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return False, json.loads(exc.read().decode("utf-8"))
        except Exception:
            return False, {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


def http_bytes_node(url: str, timeout: float = 2.5) -> bytes | None:
    req = urllib.request.Request(url, method="GET")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                return resp.read()
    except Exception:
        pass
    return None


def probe_node(node: FleetNode, timeout: float = 2.2) -> dict:
    """Query live /status (and /media/status if available) for one fleet node."""
    t0 = time.monotonic()
    base = node.normalized_url()
    ok, st = http_json_node("GET", f"{base}/status", timeout=timeout)
    ms = int(round((time.monotonic() - t0) * 1000))
    if not ok or not st.get("ok"):
        return {
            "node": node,
            "online": False,
            "latency_ms": ms,
            "error": st.get("error", "Unreachable"),
            "status": None,
            "media": None,
        }
    m_ok, m_st = http_json_node("GET", f"{base}/media/status", timeout=1.2)
    return {
        "node": node,
        "online": True,
        "latency_ms": ms,
        "error": "",
        "status": st,
        "media": m_st if (m_ok and m_st.get("ok")) else None,
    }


def probe_fleet_parallel(nodes: list[FleetNode] | None = None, timeout: float = 2.2) -> list[dict]:
    items = [n for n in (nodes if nodes is not None else load_fleet()) if n.enabled]
    if not items:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(items))) as pool:
        futs = [pool.submit(probe_node, n, timeout) for n in items]
        return [f.result() for f in futs]
