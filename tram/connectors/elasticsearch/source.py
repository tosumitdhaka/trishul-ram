"""Elasticsearch source — reads documents via search + scroll API."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Generator

from tram.core.exceptions import SourceError
from tram.interfaces.base_source import BaseSource
from tram.registry.registry import register_source

logger = logging.getLogger(__name__)
# A cleanup target must have a conservative single-token shape, not a
# list, a reserved selector, or a delimiter-containing value.
_SINGLE_SCROLL_ID = re.compile(r"[A-Za-z0-9_.+/=-]+")


def _is_individual_scroll_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.casefold() != "_all"
        and _SINGLE_SCROLL_ID.fullmatch(value) is not None
    )


@register_source("elasticsearch")
class ElasticsearchSource(BaseSource):
    """Read documents from Elasticsearch using search + scroll.

    Config:
        hosts (list[str]): Elasticsearch cluster hosts.
        index (str): Index name or pattern.
        query (dict): Elasticsearch query body. Default: match_all.
        scroll (str): Scroll context timeout. Default "2m".
        batch_size (int): Documents per scroll page. Default 500.
        username / password / api_key / ca_certs / verify_certs: auth/TLS.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.hosts: list[str] = config["hosts"]
        self.index: str = config["index"]
        self.query: dict = config.get("query", {"match_all": {}})
        self.scroll: str = config.get("scroll", "2m")
        self.batch_size: int = config.get("batch_size", 500)
        self.username: str | None = config.get("username")
        self.password: str | None = config.get("password")
        self.api_key: str | None = config.get("api_key")
        self.ca_certs: str | None = config.get("ca_certs")
        self.verify_certs: bool = config.get("verify_certs", True)

    def _build_client(self):
        try:
            from elasticsearch import Elasticsearch
        except ImportError as exc:
            raise SourceError(
                "Elasticsearch source requires elasticsearch — "
                "install with: pip install tram[elasticsearch]"
            ) from exc

        kwargs: dict = {
            "hosts": self.hosts,
            "verify_certs": self.verify_certs,
        }
        if self.ca_certs:
            kwargs["ca_certs"] = self.ca_certs
        if self.api_key:
            kwargs["api_key"] = self.api_key
        elif self.username:
            kwargs["basic_auth"] = (self.username, self.password or "")

        return Elasticsearch(**kwargs)

    def read(self) -> Generator[tuple[bytes, dict]]:
        client = self._build_client()
        last_scroll_id: str | None = None
        try:
            resp = client.search(
                index=self.index,
                body={"query": self.query, "size": self.batch_size},
                scroll=self.scroll,
            )
            scroll_id = resp["_scroll_id"]
            if _is_individual_scroll_id(scroll_id):
                last_scroll_id = scroll_id
            hits = resp["hits"]["hits"]

            while hits:
                records = [hit["_source"] for hit in hits]
                yield json.dumps(records).encode("utf-8"), {"index": self.index}

                resp = client.scroll(scroll_id=scroll_id, scroll=self.scroll)
                scroll_id = resp["_scroll_id"]
                if _is_individual_scroll_id(scroll_id):
                    last_scroll_id = scroll_id
                hits = resp["hits"]["hits"]

        except Exception as exc:
            raise SourceError(f"Elasticsearch read error: {exc}") from exc
        finally:
            # The generator owns its client and last observed cursor. Cleanup
            # must run on normal exhaustion, generator.close(), and read errors.
            # Only the latest known individual token is eligible; a failed/invalid
            # response may have rotated it to a token we never received.
            try:
                if last_scroll_id is not None:
                    try:
                        result = client.options(
                            max_retries=0, request_timeout=2.0, retry_on_timeout=False,
                        ).clear_scroll(scroll_id=last_scroll_id)
                        freed = result.get("num_freed")
                        if result.get("succeeded") is not True or type(freed) is not int or freed <= 0:
                            logger.warning("Elasticsearch scroll cleanup did not confirm a release")
                    except Exception:
                        # Don't expose a token or exception payload in cleanup
                        # diagnostics, or replace a primary read/consumer error.
                        logger.warning("Elasticsearch scroll cleanup failed")
            finally:
                try:
                    client.close()
                except Exception:
                    logger.warning("Elasticsearch client close failed")
