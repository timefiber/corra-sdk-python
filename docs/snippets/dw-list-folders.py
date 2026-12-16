identity = dw.get_caller_identity()
print(identity.access_key_id, identity.folders)

for folder in dw.get_paginator("list_drop_folders").paginate().items():
    print(folder.name, "->", folder.source_name)
