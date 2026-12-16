accepted = db.create_backup(database_id=database.id, label="before-month-end")
db.get_waiter("operation_completed").wait(operation_id=accepted.operation.id)

for backup in db.get_paginator("list_backups").paginate(database_id=database.id).items():
    print(backup.id, backup.type, backup.status, backup.completed_at)

# Restore into a new database (the original is not changed).
restored = db.restore_database(
    database_id=database.id,
    source={"type": "backup", "backup_id": backup.id},
    target={"mode": "new_database", "name": "loans-reporting-restore"},
)
