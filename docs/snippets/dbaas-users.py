accepted = db.create_database_user(
    database_id=database.id,
    username="reporting_ro",
    privileges="readonly",
)
db.get_waiter("operation_completed").wait(operation_id=accepted.operation.id)

# Corra generates and stores the password; rotate it on your schedule.
db.rotate_database_user_credentials(database_id=database.id, username="reporting_ro")
