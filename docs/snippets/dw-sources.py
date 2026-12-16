for source in dw.get_paginator("list_sources").paginate().items():
    print(source.source_id, source.name, source.kind, source.status, source.freshness)

source = dw.get_source(source_id=source.source_id)
print(source.watermark_at, source.lag_seconds, "s behind;", source.quarantined_rows, "rows quarantined")
