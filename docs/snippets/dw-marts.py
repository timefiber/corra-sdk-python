# Marts built in Corra Data Warehouse. Each published mart is also its own data source in
# Corra Intelligence (ai.list_data_sources()).
for mart in dw.get_paginator("list_marts").paginate(status="active").items():
    print(mart.mart_id, mart.name, mart.lifecycle, f"v{mart.latest_version}", mart.publish_schema)
