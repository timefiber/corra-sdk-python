import corra

session = corra.Session(profile_name="uploads", region_name="{{ cfg.default_region }}")
dw = session.client("datawarehouse")
ai = session.client("intelligence")
db = session.client("dbaas")
