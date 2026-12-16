run = ai.start_dashboard_analysis(dashboard_id="5b0f9a8e-3c1d-4e2f-9a6b-7c8d9e0f1a2b")
run = ai.get_waiter("analysis_run_complete").wait(run_id=run.run_id, max_wait_seconds=900)
print(run.summary)
for finding in run.findings:
    print(f"- {finding.title}: {finding.summary}")
