for database in db.get_paginator("list_databases").paginate(status_group="healthy").items():
    print(database.id, database.name, database.engine, database.status)

# Scale up. With high availability the change is applied with a short failover.
accepted = db.scale_database(database_id=database.id, instance_type_id="standard-4x16",
                             justification="Month-end load")
db.get_waiter("operation_completed").wait(operation_id=accepted.operation.id)
