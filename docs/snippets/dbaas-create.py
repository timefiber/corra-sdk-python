import corra

db = corra.client("dbaas")

accepted = db.create_database(
    project_id="2f6e1c3a-7b8d-4e9f-a0b1-c2d3e4f5a6b7",
    environment_id="9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
    name="loans-reporting",
    engine="postgresql",
    version="17",
    deployment_mode="ha",
    site_id="ng-lagos-1",
    instance_type_id="standard-2x8",
    storage={"profile_id": "gp3", "size_gib": 100},
)
if accepted.status == "pending_approval":
    # An approval policy applies: people approve it in Corra DBaaS.
    db.get_waiter("approval_decided").wait(approval_id=accepted.approval_request.id)
db.get_waiter("database_available").wait(database_id=accepted.resource.id, max_wait_seconds=3600)
database = db.get_database(database_id=accepted.resource.id, include=["endpoints"])
print(database.status, [(e.host, e.port) for e in database.endpoints])
