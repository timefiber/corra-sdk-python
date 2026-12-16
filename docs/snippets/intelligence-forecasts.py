source_id = "8d3e2c1b-4a5f-4b6c-8d7e-9f0a1b2c3d4e"
for section in ai.list_forecasts(data_source_id=source_id).sections:
    print(section.metric_key, section.grain, section.status)

series = ai.get_forecast(data_source_id=source_id, metric_key="loan_disbursements", grain="month")
for point in series.forecast:
    print(point.period_start, point.forecast, point.lower_80, point.upper_80)
