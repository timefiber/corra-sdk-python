import psycopg  # pip install "psycopg[binary]"

info = db.get_database_connection_info(database_id=database.id)
endpoint = info.endpoints[0]
password = my_secrets.get(info.credential.secret_reference)  # never log it
with psycopg.connect(
    host=endpoint.host,
    port=endpoint.port,
    dbname=info.database_name,
    user=info.credential.username,
    password=password,
    sslmode="verify-full",
) as conn:
    print(conn.execute("select version()").fetchone()[0])
