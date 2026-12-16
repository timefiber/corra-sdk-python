# pip install "corra[crypto]"  (sealed delivery needs the cryptography package)
delivered = db.deliver_database_user_credential_password(
    database_id=database.id,
    username="reporting_ro",
    purpose="Nightly reporting job",
)
if delivered.approval_required:
    # The organisation's approval policy applies: people approve it in Corra DBaaS, then ask again.
    db.get_waiter("approval_decided").wait(approval_id=delivered.approval_id)
    delivered = db.deliver_database_user_credential_password(
        database_id=database.id, username="reporting_ro", purpose="Nightly reporting job")

# Store it in your own secret store at once: each credential version is delivered once.
my_secrets.put("loans-reporting/reporting_ro", delivered.password.get_secret_value())
print(delivered.username, "version", delivered.credential_version, delivered.password)  # password prints masked
