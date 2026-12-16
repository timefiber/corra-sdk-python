"""Paginators: every page of a list operation, without handling tokens yourself.

::

    paginator = dw.get_paginator("list_uploads")
    for page in paginator.paginate(folder="loans-daily"):
        for upload in page.items:
            ...

    everything = paginator.paginate(folder="loans-daily").build_full_result()

Each list operation's contract says how it pages (``x-corra-pagination``) and the paginator
hides which: ``max_results`` + ``next_token`` (Corra Intelligence, Corra Data Warehouse),
``limit`` + ``cursor`` with ``page.next_cursor`` (Corra DBaaS), and ``limit`` + ``after_seq``
(Corra DBaaS ``ListOperationEvents``: the next page starts after the last item's ``seq``; a
short page is the last).

``pagination_config`` (or boto3's ``PaginationConfig``) takes ``max_items`` (stop after that
many items, then ``resume_token`` says where to carry on), ``page_size`` and
``starting_token`` (a ``resume_token`` from before).
"""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, Iterator, List, Mapping, Optional

from .objects import CorraList, CorraObject


def _get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, CorraObject):
            cur = cur.get(part)
        elif isinstance(cur, Mapping):
            cur = cur.get(part)
        else:
            return None
    return cur


def _encode_token(data: Dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()


def _decode_token(token: str) -> Dict[str, Any]:
    try:
        data = json.loads(base64.urlsafe_b64decode(token.encode()))
        if isinstance(data, dict) and "t" in data:
            return data
    except (ValueError, TypeError):
        pass
    return {"t": token, "s": 0}


def _config_value(cfg: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if cfg.get(name) is not None:
            return cfg[name]
    return None


class Paginator:
    """Makes :class:`PageIterator` objects for one list operation."""

    def __init__(self, client: Any, name: str, config: Mapping[str, Any]) -> None:
        self._client = client
        self.name = name
        self.config = dict(config)
        self.operation_name: str = config["operation"]
        self.result_key: str = config.get("result_key", "")

    def paginate(self, pagination_config: Optional[Mapping[str, Any]] = None,
                 PaginationConfig: Optional[Mapping[str, Any]] = None,  # noqa: N803 (boto3 spelling)
                 **params: Any) -> "PageIterator":
        cfg = dict(PaginationConfig or {})
        cfg.update(pagination_config or {})
        return PageIterator(self, params, cfg)

    def __repr__(self) -> str:
        return f"Paginator({self.name!r})"


class PageIterator:
    """Iterate pages; :meth:`items` iterates the items across pages."""

    def __init__(self, paginator: Paginator, params: Mapping[str, Any], cfg: Mapping[str, Any]) -> None:
        self._paginator = paginator
        self._params = dict(params)
        self._max_items = _config_value(cfg, "max_items", "MaxItems")
        self._page_size = _config_value(cfg, "page_size", "PageSize")
        self._starting = _config_value(cfg, "starting_token", "StartingToken")
        self.resume_token: Optional[str] = None

    def _items_of(self, page: Any) -> List[Any]:
        key = self._paginator.result_key
        if not key:
            return list(page) if isinstance(page, list) else []
        value = _get_path(page, key)
        return list(value) if isinstance(value, list) else []

    def _set_items(self, page: Any, items: List[Any]) -> Any:
        key = self._paginator.result_key
        if not key:
            trimmed = CorraList(items)
            trimmed.response_metadata = getattr(page, "response_metadata", None)
            return trimmed
        page[key] = items  # only top-level result keys are used
        return page

    def __iter__(self) -> Iterator[Any]:
        cfg = self._paginator.config
        client = self._paginator._client
        offset_mode = cfg.get("mode") == "offset"
        sequence_mode = cfg.get("mode") == "sequence"
        input_token = cfg["input_token"]
        limit_key = cfg.get("limit_key")
        params = dict(self._params)
        if limit_key and self._page_size is not None:
            params[limit_key] = self._page_size
        page_size = params.get(limit_key) if limit_key else None
        if (offset_mode or sequence_mode) and page_size is None and limit_key:
            page_size = int(cfg.get("default_page_size") or 50)
            params[limit_key] = page_size
        token: Any = None
        skip = 0
        if self._starting:
            start = _decode_token(self._starting)
            token, skip = start["t"], int(start.get("s") or 0)
        elif input_token in params:
            token = params.pop(input_token)
        if offset_mode and token is None:
            token = 0
        yielded = 0
        seen_tokens = set()
        while True:
            call = dict(params)
            if token is not None:
                call[input_token] = token
            page = client._make_api_call(self._paginator.operation_name, call)
            items = self._items_of(page)
            if skip:
                items = items[skip:]
                page = self._set_items(page, items)
            if offset_mode:
                next_token: Any = int(token) + skip + len(items) if len(items) + skip >= int(page_size or 0) else None
            elif sequence_mode:
                full = len(items) + skip >= int(page_size or 0) and bool(items)
                next_token = _get_path(items[-1], cfg.get("sequence_key", "seq")) if full else None
            else:
                next_token = _get_path(page, cfg["output_token"])
                more = _get_path(page, cfg["more_results"]) if cfg.get("more_results") else None
                if more is False:
                    next_token = None
            skip = 0
            if self._max_items is not None and yielded + len(items) >= int(self._max_items):
                keep = int(self._max_items) - yielded
                if keep < len(items):
                    self.resume_token = _encode_token({"t": token, "s": keep})
                elif next_token not in (None, ""):
                    self.resume_token = _encode_token({"t": next_token, "s": 0})
                yield self._set_items(page, items[:keep]) if keep < len(items) else page
                return
            yielded += len(items)
            yield page
            if next_token in (None, "") or (not offset_mode and next_token in seen_tokens):
                self.resume_token = None
                return
            if not offset_mode:
                seen_tokens.add(next_token)
            token = next_token

    def items(self) -> Iterator[Any]:
        """Every item across the pages (the list each page holds)."""
        for page in self:
            yield from self._items_of(page)

    def build_full_result(self) -> Dict[str, Any]:
        """``{result_key: [every item]}`` (plus ``next_token`` when ``max_items`` stopped early)."""
        key = self._paginator.result_key or "items"
        everything = list(self.items())
        result: Dict[str, Any] = {key: everything}
        if self.resume_token:
            result["next_token"] = self.resume_token
        return result
