from corra.exceptions import WaiterError

# Wait until Corra Data Warehouse has loaded the file.
try:
    upload = dw.get_waiter("upload_loaded").wait(upload_id=upload.upload_id, max_wait_seconds=1800)
    print(f"{upload.file_name}: {upload.load.status}, {upload.load.rows_loaded} rows loaded")
except WaiterError as err:
    # held (its columns changed: a person decides in Corra Data Warehouse) or failed.
    print("Not loaded:", err.reason, err.last_response.load.status_label)
