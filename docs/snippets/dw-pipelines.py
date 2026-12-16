import time

for pipeline in dw.get_paginator("list_pipelines").paginate().items():
    print(pipeline.pipeline_id, pipeline.title, pipeline.schedule_state)

# Start a run (needs the Data Engineer role). It is accepted as an operation first.
operation = dw.start_pipeline_run(pipeline_id=pipeline.pipeline_id, note="Re-run after the late file")
while operation.state in ("accepted", "running"):
    time.sleep(5)
    operation = dw.get_pipeline_operation(operation_id=operation.operation_id)

# The operation names the run it made; wait until the run has finished.
run = dw.get_waiter("pipeline_run_complete").wait(
    pipeline_id=pipeline.pipeline_id, run_id=operation.result.run_id, max_wait_seconds=3600)
print(run.display_id, run.status, run.ended_at)
for task in run.tasks:
    print(" ", task.task_id, task.status, task.rows_inserted)
