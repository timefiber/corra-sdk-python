for database in db.get_paginator("list_databases").paginate().items():
    print(database.id, database.name, database.engine, database.status)
