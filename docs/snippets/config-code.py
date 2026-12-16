import corra
from corra.config import Config

config = Config(
    region_name="{{ cfg.default_region }}",
    retries={"mode": "standard", "max_attempts": 5},
    connect_timeout=10,
    read_timeout=60,
    ca_bundle="/etc/pki/tls/certs/corporate-ca.pem",
)
dw = corra.client("datawarehouse", config=config)
ai = corra.client("intelligence", config=config)
