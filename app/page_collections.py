"""Frozen, site-specific read-only page traversal contracts."""
import asyncio
from typing import Literal

from pydantic import Field

from app.product_assets import Input, require


class OrderListCollection(Input):
    id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
    state: Literal["", "draft", "confirmed", "shipped", "completed", "cancelled"] = ""
    number: str = Field(default="", max_length=100)
    customer: str = Field(default="", max_length=100)
    max_pages: int = Field(default=20, strict=True, ge=1, le=100)


async def collect_order_list(page, namespace, declaration):
    from urllib.parse import parse_qs, urlsplit

    spec = OrderListCollection.model_validate(declaration)
    await page.locator('#filters input[name="number"]').fill(spec.number)
    await page.locator('#filters select[name="state"]').select_option(spec.state)
    await page.locator('#filters select[name="customer"]').select_option(spec.customer)
    pages = []
    expected_query = {"namespace": namespace, "number": spec.number, "state": spec.state, "customer": spec.customer}
    for index in range(spec.max_pages):
        async with page.expect_response(lambda response: urlsplit(response.url).path == "/api/orders"
                and response.request.method == "GET", timeout=5000) as pending:
            await page.locator('#filters button[type="submit"]' if index == 0 else '#next').click()
        response = await pending.value
        require(response.status == 200, "PAGE_COLLECTION_RESPONSE_UNAVAILABLE")
        raw = await response.body()
        require(len(raw) <= 500000, "PAGE_COLLECTION_RESPONSE_TOO_LARGE")
        data = await response.json()
        query = parse_qs(urlsplit(response.url).query, keep_blank_values=True)
        require(all(query.get(key, [""]) == [value] for key, value in expected_query.items())
            and set(query) <= set(expected_query) | {"page", "size"}, "PAGE_COLLECTION_QUERY_DRIFT")
        require(type(data.get("page")) is int and data["page"] == index + 1
            and type(data.get("size")) is int and data["size"] == 10
            and type(data.get("total")) is int and 0 <= data["total"] <= 1000
            and isinstance(data.get("items"), list), "PAGE_COLLECTION_RESPONSE_INVALID")
        ids = [row["id"] for row in data["items"]]
        require(all(isinstance(oid, str) for oid in ids), "PAGE_COLLECTION_ID_INVALID")
        for _ in range(50):
            dom_ids = await page.locator('table tbody [data-order]').evaluate_all("rows => rows.map(row => row.dataset.order)")
            if dom_ids == ids:
                break
            await asyncio.sleep(.1)
        require(dom_ids == ids, "PAGE_COLLECTION_DOM_RESPONSE_CONFLICT")
        pages.append({**data, "query": expected_query, "dom_ids": dom_ids})
        if data["page"] * data["size"] >= data["total"]:
            require(await page.locator('#next').is_disabled(), "PAGE_COLLECTION_NEXT_STATE_CONFLICT")
            return {"pages": pages, "page_identity_valid": True, "collector_version": "order-list-ui-v1"}
        require(not await page.locator('#next').is_disabled(), "PAGE_COLLECTION_MISSING_NEXT")
    raise ValueError("PAGE_COLLECTION_PAGE_LIMIT_EXCEEDED")
