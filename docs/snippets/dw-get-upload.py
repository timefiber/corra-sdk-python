upload = dw.get_upload(upload_id=upload.upload_id)
print(upload.status)       # uploading, uploaded, aborted or expired
print(upload.load.status)  # waiting, loading, loaded, held, failed or paused
