# A scheduled analysis: the agent analyses a dashboard every Monday at 07:00 Lagos time.
schedule = ai.create_scheduled_analysis(
    name="Weekly loan book review",
    source={"type": "dashboard", "id": "5b0f9a8e-3c1d-4e2f-9a6b-7c8d9e0f1a2b"},
    objectives=["material_changes", "anomalies"],
    comparison="previous_week",
    schedule={"recurrence": {"frequency": "weekly", "weekday": 1, "time": "07:00"},
              "timezone": "Africa/Lagos"},
)
print(schedule.schedule_id, schedule.display_status, schedule.next_run_at)

# Run it now, and wait for the run to finish.
started = ai.run_scheduled_analysis(schedule_id=schedule.schedule_id)
run = ai.get_waiter("scheduled_analysis_run_complete").wait(
    schedule_id=schedule.schedule_id, run_id=started.run.run_id, max_wait_seconds=1800)
print(run.run_label, run.status, run.outcome)

for past in ai.get_paginator("list_scheduled_analysis_runs").paginate(schedule_id=schedule.schedule_id).items():
    print(past.run_label, past.status, past.completed_at)
