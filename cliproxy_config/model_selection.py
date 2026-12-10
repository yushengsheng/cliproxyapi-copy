"""Model-source and selection state, independent of desktop widgets."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace

from .config import effective_model_settings, validate_connection
from .crypto import ConfigError
from .gateway import Gateway, make_connection


@dataclass
class ModelSelection:
    gateway: Gateway | None = field(default=None, repr=False)
    imported_payload: dict | None = field(default=None, repr=False)
    selected: set[str] = field(default_factory=set)
    key_index: int = -1
    default_model: str = ""

    @property
    def models(self) -> tuple[dict, ...]:
        return self.gateway.models if self.gateway else ()

    @property
    def choices(self) -> tuple[str, ...]:
        return tuple(row["id"] for row in self.models if row["id"] in self.selected)

    def clear(self) -> None:
        self.gateway = None
        self.imported_payload = None
        self.selected.clear()
        self.key_index = -1
        self.default_model = ""

    def use_gateway(self, gateway: Gateway) -> None:
        self.clear()
        self.gateway = gateway
        self.key_index = 0 if gateway.keys else -1

    def switch_key(self, index: int) -> bool:
        gateway = self.gateway
        if not gateway or not 0 <= index < len(gateway.keys):
            return False
        if index == self.key_index and gateway.models:
            return False
        self.clear()
        self.gateway = replace(gateway, models=())
        self.key_index = index
        return True

    def use_models(self, models: tuple[dict, ...]) -> None:
        if not self.gateway:
            raise ConfigError("请先获取或导入模型。")
        self.gateway = replace(self.gateway, models=models)

    def use_connection(self, payload: dict) -> None:
        payload = deepcopy(validate_connection(payload))
        # This owned catalog is also the source for the gateway's read-only view.
        # Exports copy rows in make_connection; the caller's data stays isolated.
        models = tuple({"id": row["slug"], "owned_by": "导入节点", "codex": row}
                       for row in payload["catalog"]["models"])
        self.use_gateway(Gateway(payload["base_url"], (payload["api_key"],), models,
                                 source=payload.get("source", "cliproxyapi")))
        self.imported_payload = payload
        self.selected.update(row["id"] for row in models)
        self.default_model = payload["model"]

    def _sync_default(self) -> None:
        choices = self.choices
        if self.default_model not in choices:
            self.default_model = choices[0] if choices else ""

    def toggle(self, name: str) -> None:
        if name not in {row["id"] for row in self.models}:
            return
        if name in self.selected:
            self.selected.remove(name)
        else:
            self.selected.add(name)
        self._sync_default()

    def select_all(self, enabled: bool) -> None:
        self.selected = {row["id"] for row in self.models} if enabled else set()
        self._sync_default()

    def payload(self) -> dict:
        gateway = self.gateway
        if not gateway or not self.selected or not 0 <= self.key_index < len(gateway.keys):
            raise ConfigError("请先获取或导入模型，再勾选要使用的模型。")
        rows = [row for row in gateway.models if row["id"] in self.selected]
        payload = make_connection(gateway.base_url, gateway.keys[self.key_index], rows, self.default_model,
                                  require_capabilities=False, source=gateway.source)
        if self.imported_payload:
            payload["provider_settings"].update(self.imported_payload["provider_settings"])
            if payload["model"] == self.imported_payload["model"]:
                payload["model_settings"].update(self.imported_payload["model_settings"])
            payload["model_settings"] = effective_model_settings(payload)
            return validate_connection(payload)
        return payload
