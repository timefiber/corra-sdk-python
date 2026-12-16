import corra

# Which access key, organisation and permissions do these credentials stand for?
dw = corra.client("datawarehouse")
me = dw.get_caller_identity()
print(me.access_key_id, me.organisation_id, me.environment, me.roles)
print("folders:", me.folders, "token expires:", me.token_expires_at)

# corra.client("intelligence") and corra.client("dbaas") answer get_caller_identity() too,
# with that product's roles and permissions.
