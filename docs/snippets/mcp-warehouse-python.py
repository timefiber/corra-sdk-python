import asyncio

from corra.exceptions import AccessDeniedError, ThrottlingError
from corra.mcp import warehouse_client


async def main():
    # The workload's Audience, Client ID and private key file come from CORRA_MCP_WAREHOUSE_URL,
    # CORRA_MCP_WAREHOUSE_CLIENT_ID and CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE (or the profile in
    # ~/.corra/config). The SDK discovers the token endpoint, signs a private_key_jwt assertion and
    # renews the access token for you.
    async with warehouse_client() as warehouse:
        for dataset in (await warehouse.list_datasets())["datasets"]:
            print(dataset["name"], dataset["access"])

        metric = (await warehouse.find_metrics(search="disbursement"))["metrics"][0]
        try:
            # A long query answers with a job; the SDK polls it until it ends.
            result = await warehouse.query_metric(
                metric_id=metric["id"], grain="month",
                time_range={"start": "2026-01-01", "end": "2026-10-31"})
        except ThrottlingError as err:
            print("Daily budget reached; it resets at", err.details["budget_resets_at"])
            return
        except AccessDeniedError as err:
            # A deny event the tenant sees on its Warehouse MCP page.
            print("Refused:", err.code, err.details.get("deny_event_id"))
            return

        columns = [column["name"] for column in result["columns"]]
        for row in result["rows"]:
            print(dict(zip(columns, row)))
        print("evidence:", result["evidence"]["call_id"])


asyncio.run(main())
