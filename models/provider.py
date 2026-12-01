"""Provider dataclass and phase/status enums."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Phase(str, Enum):
    PLAN = "plan"
    DISCOVER = "discover"
    SCRIPT = "script"
    VERIFY = "verify"
    DONE = "done"
    EXPORTED = "exported"


class Status(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"


PHASE_LABELS = {
    Phase.PLAN: "Plan de web",
    Phase.DISCOVER: "Descubrimiento",
    Phase.SCRIPT: "Creación Script",
    Phase.VERIFY: "Subir a web",
    Phase.DONE: "Finalizado",
    Phase.EXPORTED: "Exportado",
}

PHASE_COLORS = {
    Phase.PLAN: "#bb9af7",       # purple
    Phase.DISCOVER: "#e0af68",   # amber
    Phase.SCRIPT: "#ff9e64",     # orange
    Phase.VERIFY: "#7dcfff",     # cyan — upload to web
    Phase.DONE: "#9ece6a",       # green
    Phase.EXPORTED: "#bb9af7",   # purple
}

STATUS_LABELS = {
    Status.IDLE: "En espera",
    Status.RUNNING: "Ejecutando",
    Status.PAUSED: "Pausado",
    Status.ERROR: "Error",
}


@dataclass
class Provider:
    id: int
    name: str
    url: str
    phase: Phase
    status: Status
    selectors_json: str = "{}"
    pagination_json: str = "{}"
    crawl_state_json: str = "{}"
    scrape_script: str = ""
    scrape_script_version: int = 0
    scrape_script_name: str = ""
    normalize_json: str = "{}"
    normalize_json_name: str = ""
    error_msg: str = ""
    region: str = ""
    is_saved: bool = False
    created_at: str = ""
    updated_at: str = ""

    # Runtime only (not persisted)
    discovered_count: int = 0
    verified_count: int = 0
    valid_count: int = 0
    invalid_count: int = 0

    @property
    def selectors(self) -> dict:
        try:
            return json.loads(self.selectors_json) if self.selectors_json else {}
        except json.JSONDecodeError:
            return {}

    @selectors.setter
    def selectors(self, val: dict):
        self.selectors_json = json.dumps(val, ensure_ascii=False)

    @property
    def pagination(self) -> dict:
        try:
            return json.loads(self.pagination_json) if self.pagination_json else {}
        except json.JSONDecodeError:
            return {}

    @pagination.setter
    def pagination(self, val: dict):
        self.pagination_json = json.dumps(val, ensure_ascii=False)

    @property
    def crawl_state(self) -> dict:
        try:
            return json.loads(self.crawl_state_json) if self.crawl_state_json else {}
        except json.JSONDecodeError:
            return {}

    @crawl_state.setter
    def crawl_state(self, val: dict):
        self.crawl_state_json = json.dumps(val, ensure_ascii=False)

    @property
    def normalize_rules(self) -> dict:
        try:
            data = json.loads(self.normalize_json) if self.normalize_json else {}
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def has_scrape_script(self) -> bool:
        return bool(str(self.scrape_script or "").strip())

    @property
    def has_normalize_rules(self) -> bool:
        return bool(self.normalize_rules)

    @property
    def domain(self) -> str:
        from urllib.parse import urlparse
        try:
            host = urlparse(self.url).netloc
            return host.replace("www.", "") if host else self.name
        except Exception:
            return self.name

    @property
    def phase_label(self) -> str:
        return PHASE_LABELS.get(self.phase, self.phase.value)

    @property
    def phase_color(self) -> str:
        return PHASE_COLORS.get(self.phase, "#888888")


@dataclass
class DiscoveredUrl:
    id: int
    provider_id: int
    url: str
    description: str = ""
    is_valid: Optional[bool] = None  # None=not checked, True=ok, False=failed
    error_msg: str = ""
    selected: bool = True
    created_at: str = ""
    sample_json: str = "{}"

    @property
    def sample(self) -> dict:
        """Returns the first sample as dict (backwards compat)."""
        samples = self.samples
        if isinstance(samples, list):
            return samples[0] if samples else {}
        if isinstance(samples, dict):
            return samples
        return {}

    @property
    def samples(self) -> list:
        """Returns list of product samples extracted during verification."""
        try:
            data = json.loads(self.sample_json) if self.sample_json else []
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and data:
                return [data]  # legacy single-sample format
            return []
        except Exception:
            return []
