"""Minimal client for the Toxiproxy HTTP API (https://github.com/Shopify/toxiproxy#http-api)."""

from typing import Any

import httpx


class Toxiproxy:
    def __init__(self, base_url: str, client: httpx.Client | None = None):
        self.client = client or httpx.Client(base_url=base_url, timeout=10)

    def add_toxic(
        self,
        proxy: str,
        name: str,
        kind: str,
        attributes: dict[str, Any],
    ) -> None:
        response = self.client.post(
            f"/proxies/{proxy}/toxics",
            json={
                "name": name,
                "type": kind,
                "stream": "downstream",
                "toxicity": 1.0,
                "attributes": attributes,
            },
        )
        response.raise_for_status()

    def remove_toxic(self, proxy: str, name: str) -> None:
        response = self.client.delete(f"/proxies/{proxy}/toxics/{name}")
        if response.status_code != 404:
            response.raise_for_status()

    def reset(self) -> None:
        """Enable every proxy and remove every toxic."""
        self.client.post("/reset").raise_for_status()

    def close(self) -> None:
        self.client.close()


class Toxiproxies:
    """The stack's Toxiproxy plus one per external dependency, addressed by proxy name."""

    def __init__(self, main: Toxiproxy, extra: dict[str, Toxiproxy] | None = None):
        self.main = main
        self.extra = extra or {}

    def _for(self, proxy: str) -> Toxiproxy:
        return self.extra.get(proxy, self.main)

    def add_toxic(self, proxy: str, name: str, kind: str, attributes: dict[str, Any]) -> None:
        self._for(proxy).add_toxic(proxy, name, kind, attributes)

    def remove_toxic(self, proxy: str, name: str) -> None:
        self._for(proxy).remove_toxic(proxy, name)

    def reset(self) -> None:
        for client in (self.main, *self.extra.values()):
            client.reset()

    def close(self) -> None:
        for client in (self.main, *self.extra.values()):
            client.close()
