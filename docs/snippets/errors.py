from corra.exceptions import ClientError, CorraError

try:
    dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")
except dw.exceptions.FolderNotPermittedError as err:
    print("This access key may not upload to that folder.", err.request_id)
except ClientError as err:
    # Corra refused the request. Branch on the stable code; quote the request id to support.
    print(err.code, err.message, err.request_id)
    if err.code == "VALIDATION_FAILED":
        print(err.details)  # e.g. {"fields": {"file_name": "already in the folder"}}
    raise
except CorraError:
    # No usable response: no credentials, a network failure after every retry,
    # or a local check such as a file that is not CSV.
    raise
