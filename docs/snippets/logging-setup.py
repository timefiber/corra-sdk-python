import logging
import corra

# Everything the SDK logs is under the "corra" logger.
corra.set_stream_logger("corra", logging.DEBUG)

# Or use your application's own logging configuration:
logging.getLogger("corra").setLevel(logging.INFO)
