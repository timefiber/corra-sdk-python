for item in ai.get_paginator("list_dashboards").paginate(status="published").items():
    print(item.dashboard_id, item.title)

dashboard = ai.get_dashboard(dashboard_id=item.dashboard_id)
for chart in dashboard.charts or []:
    data = ai.get_chart_data(chart_id=chart.chart_id)
    print(chart.title, data.columns, f"{data.row_count} rows")
    for row in data.data[:5]:
        print(row)
