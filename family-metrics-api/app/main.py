from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from typing import Dict, List, Optional, Any
from prometheus_client import CollectorRegistry, Gauge, generate_latest, CONTENT_TYPE_LATEST
import regex as re
import json
import os
from datetime import datetime
import requests

DATA_DIR = os.getenv("DATA_DIR", "/app/data")
MEMBERS_FILE = os.path.join(DATA_DIR, "members.json")
METRICS_CATALOG_FILE = os.path.join(DATA_DIR, "metrics_catalog.json")

LMSTUDIO_BASE_URL = os.getenv("LMSTUDIO_BASE_URL", "http://host.docker.internal:1234/v1")
LMSTUDIO_API_KEY = os.getenv("LMSTUDIO_API_KEY", "")
MODEL = os.getenv("MODEL", "gpt-3.5-turbo")  # placeholder name; LM Studio will map to local model

os.makedirs(DATA_DIR, exist_ok=True)

# ---------- Data Models ----------
class Member(BaseModel):
    name: str
    nicknames: List[str] = []

class IngestPayload(BaseModel):
    text: str

class MemberUpdate(BaseModel):
    name: Optional[str] = None
    nicknames: Optional[List[str]] = None

# ---------- Managers ----------
class MemberManager:
    def __init__(self, path: str):
        self.path = path
        self.members: Dict[str, Member] = {}
        self.nickname_map: Dict[str, str] = {}
        self.load()

    def load(self):
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in raw.get("members", {}).items():
                self.members[k] = Member(**v)
            self.rebuild_nickname_map()
        else:
            self.save()

    def save(self):
        data = {"members": {k: m.model_dump() for k, m in self.members.items()}}
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def rebuild_nickname_map(self):
        self.nickname_map = {}
        for m in self.members.values():
            self.nickname_map[m.name.lower()] = m.name
            for n in m.nicknames:
                self.nickname_map[n.lower()] = m.name

    def upsert_member(self, name: str):
        proper = name.strip()
        if proper.lower() in self.nickname_map:
            return self.nickname_map[proper.lower()]
        if proper not in self.members:
            self.members[proper] = Member(name=proper, nicknames=[])
            self.rebuild_nickname_map()
            self.save()
        return proper

    def add_or_update(self, name: str, nicknames: Optional[List[str]] = None):
        primary = self.upsert_member(name)
        if nicknames is not None:
            nicks = [n for n in set(nicknames) if n.lower() != primary.lower()]
            self.members[primary].nicknames = nicks
            self.rebuild_nickname_map()
            self.save()
        return primary

    def resolve_name(self, token: str) -> Optional[str]:
        return self.nickname_map.get(token.lower())

    def all_member_names(self) -> List[str]:
        return list(self.members.keys())

# Catalog to persist known metric fields (canonical names, units, descriptions)
class MetricsCatalog:
    def __init__(self, path: str):
        self.path = path
        self.catalog: Dict[str, Dict[str, Any]] = {}
        self.aliases: Dict[str, str] = {}
        self.load()

    def load(self):
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and 'catalog' in data:
                self.catalog = data.get('catalog', {})
                self.aliases = data.get('aliases', {})
            else:
                # Backward compat: older file stored catalog directly
                self.catalog = data
                self.aliases = {}
        else:
            self.save()

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"catalog": self.catalog, "aliases": self.aliases}, f, indent=2)

    def canonicalize_key(self, key: str) -> str:
        # map aliases first
        k = key.strip().lower()
        # resolve through alias map if present
        k = self.aliases.get(k, k)
        # snake_case normalization
        k = re.sub(r"[^A-Za-z0-9]+", "_", k).strip("_")
        return k

    def ensure(self, key: str, display_name: Optional[str] = None, unit: Optional[str] = None, description: str = "") -> str:
        canon = self.canonicalize_key(key)
        prom_name = f"family_{canon}"
        if prom_name not in self.catalog:
            self.catalog[prom_name] = {
                "display_name": display_name or canon,
                "unit": unit or "",
                "description": description or canon,
            }
            self.save()
        return prom_name

# Metrics manager (Prometheus)
class MetricsManager:
    def __init__(self):
        self.registry = CollectorRegistry()
        self.metrics: Dict[str, Gauge] = {}

    def ensure_gauge(self, metric_name: str, help_text: str = "") -> Gauge:
        if metric_name not in self.metrics:
            self.metrics[metric_name] = Gauge(metric_name, help_text or metric_name, ["member"], registry=self.registry)
        return self.metrics[metric_name]

    def set_value(self, metric_name: str, member: str, value: float, help_text: str = ""):
        g = self.ensure_gauge(metric_name, help_text)
        g.labels(member=member).set(value)

# ---------- AI Ingestor ----------
SYSTEM_PROMPT = (
    "You are a data normalizer for a family time-series database. "
    "Given a user sentence, output STRICT JSON capturing metrics. "
    "Map nicknames to person names only if explicitly stated; otherwise keep names as-is. "
    "Favor standard metric keys (snake_case, with units if obvious, e.g., 'heartrate_bpm'). "
    "Booleans become true/false; counts become numbers. "
    "If the phrase indicates 'Only X and Y did Z', you may set 'others_false': true on that metric.
"
    "Schema:
"
    "{
"
    '  "members": ["Name1","Name2", ...],
'
    '  "metrics": [
'
    '     {
'
    '       "member": "Name1",
'
    '       "metric_key": "heartrate_bpm",
'
    '       "value": 65,
'
    '       "unit": "bpm",
'
    '       "display_name": "Heart Rate",
'
    '       "others_false": false
'
    "     }
"
    "  ]
"
    "}
"
    "Return ONLY JSON."
)

class SemanticIngestor:
    def __init__(self, members: MemberManager, metrics: MetricsManager, catalog: MetricsCatalog):
        self.members = members
        self.metrics = metrics
        self.catalog = catalog

    def _call_lmstudio(self, text: str) -> Dict[str, Any]:
        url = f"{LMSTUDIO_BASE_URL.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if LMSTUDIO_API_KEY:
            headers["Authorization"] = f"Bearer {LMSTUDIO_API_KEY}"
        payload = {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text}
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"}
        }
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        content = data["choices"][0]["message"]["content"]
        return json.loads(content)

    def _fallback_rules(self, text: str) -> Dict[str, Any]:
        # Basic heuristic fallback for heart rate and chores
        tokens = re.findall(r"[A-Za-z][A-Za-z\-']+", text)
        mentioned = []
        for t in tokens:
            t_clean = t
            if t_clean.lower().endswith("'s") or t_clean.lower().endswith("’s"):
                t_clean = t_clean[:-2]
            resolved = self.members.resolve_name(t_clean)
            if resolved and resolved not in mentioned:
                mentioned.append(resolved)

        hr = re.search(r"(?:heart\s*rate|heartrate|bpm)\s*(?:is|=|:)?\s*(\d{2,3})", text, re.I)
        metrics = []
        if hr and mentioned:
            val = float(hr.group(1))
            for m in mentioned:
                metrics.append({"member": m, "metric_key": "heartrate_bpm", "value": val, "unit": "bpm", "display_name": "Heart Rate"})

        only_match = re.search(r"^\s*Only\s+(.+?)\s+completed\s+all\s+chores\s*\.?\s*$", text, re.I)
        if only_match:
            names = re.split(r"\s*(?:,|and)\s*", only_match.group(1).strip())
            for n in names:
                n2 = re.sub(r"[\.'’]", "", n).strip()
                metrics.append({"member": n2, "metric_key": "chores_completed", "value": True, "unit": "bool", "display_name": "Chores Completed", "others_false": True})
        return {"members": mentioned, "metrics": metrics}

    def ingest(self, text: str) -> Dict[str, Any]:
        try:
            parsed = self._call_lmstudio(text)
        except Exception as e:
            parsed = self._fallback_rules(text)

        results = []
        listed_true_by_metric = {}

        # Normalize and upsert members
        all_members_before = set(self.members.all_member_names())
        for m in parsed.get("members", []):
            self.members.upsert_member(m)

        # Apply metrics
        for item in parsed.get("metrics", []):
            member = item.get("member")
            if member:
                member = self.members.upsert_member(member)
            metric_key = item.get("metric_key", "unknown_metric")
            # Apply alias/canonicalization
            metric_key = catalog.canonicalize_key(metric_key)
            unit = item.get("unit") or ""
            display = item.get("display_name") or metric_key
            value = item.get("value")

            # Convert bools to 1/0
            if isinstance(value, bool):
                numeric = 1.0 if value else 0.0
            else:
                try:
                    numeric = float(value)
                except Exception:
                    # Not a number: skip this metric
                    continue

            prom_name = self.catalog.ensure(metric_key, display_name=display, unit=unit, description=display)
            help_text = f"{display} ({unit})".strip()

            if member:
                self.metrics.set_value(prom_name, member, numeric, help_text)
                results.append({"member": member, "metric": prom_name, "value": numeric})
                if item.get("others_false") and numeric == 1.0:
                    listed_true_by_metric.setdefault(prom_name, set()).add(member)

        # Handle 'others_false' semantics: set 0 for all not listed
        for prom_name, true_set in listed_true_by_metric.items():
            for m in self.members.all_member_names():
                if m not in true_set:
                    self.metrics.set_value(prom_name, m, 0.0, prom_name)
                    results.append({"member": m, "metric": prom_name, "value": 0.0})

        return {"text": text, "parsed": results}

# ---------- App ----------
app = FastAPI(title="Family Metrics API", version="0.2.0 (AI)" )
members = MemberManager(MEMBERS_FILE)
catalog = MetricsCatalog(METRICS_CATALOG_FILE)
metrics = MetricsManager()
ingestor = SemanticIngestor(members, metrics, catalog)

@app.get("/", summary="Health check")
def read_root():
    return {"status": "ok", "service": "family-metrics-api"}

@app.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
def metrics_endpoint():
    return PlainTextResponse(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

@app.post("/ingest")
def ingest(payload: IngestPayload):
    res = ingestor.ingest(payload.text)
    return res

# ----- Member management -----
@app.get("/members")
def list_members():
    return {"members": [m.model_dump() for m in members.members.values()]}

@app.post("/members")
def create_or_update_member(m: Member):
    primary = members.add_or_update(m.name, m.nicknames)
    return {"ok": True, "member": members.members[primary].model_dump()}

@app.patch("/members/{name}")
def patch_member(name: str, upd: MemberUpdate):
    primary = members.resolve_name(name) or name
    if primary not in members.members:
        raise HTTPException(status_code=404, detail="Member not found")
    m = members.members[primary]
    if upd.name:
        new_primary = upd.name.strip()
        if new_primary != primary:
            members.members[new_primary] = Member(name=new_primary, nicknames=m.nicknames)
            del members.members[primary]
            primary = new_primary
    if upd.nicknames is not None:
        members.members[primary].nicknames = upd.nicknames
    members.rebuild_nickname_map()
    members.save()
    return {"ok": True, "member": members.members[primary].model_dump()}
