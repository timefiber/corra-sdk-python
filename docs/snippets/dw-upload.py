import corra

# Credentials and region come from the default chain:
# environment variables, then ~/.corra/credentials and ~/.corra/config.
dw = corra.client("datawarehouse")

upload = dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")
print(f"Uploaded {upload.file_name} ({upload.size_bytes} bytes): {upload.upload_id}")
