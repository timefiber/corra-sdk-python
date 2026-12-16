paginator = dw.get_paginator("list_uploads")
for page in paginator.paginate(folder="loans-daily", status="uploaded"):
    for upload in page.items:
        print(upload.file_name, upload.load.status, upload.completed_at)
