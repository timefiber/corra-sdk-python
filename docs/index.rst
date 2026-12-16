Corra SDK for Python
====================

The Corra SDK for Python (``pip install corra``) lets programs use **Corra Intelligence**,
**Corra Data Warehouse** and **Corra DBaaS**, one client per product, in the style of boto3.

.. code-block:: python

   import corra

   dw = corra.client("datawarehouse")
   upload = dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")
   upload = dw.get_waiter("upload_loaded").wait(upload_id=upload.upload_id, max_wait_seconds=1800)
   print(upload.file_name, upload.load.status, upload.load.rows_loaded)

This is the API reference. The developer guide (credentials, configuration, retries, logging,
tutorials) is at https://docs.corra.timefiber.co/sdk-for-python/latest/developer-guide/index.html.

.. toctree::
   :maxdepth: 2
   :caption: Reference

   reference/core
   reference/services/index
   reference/errors
   reference/helpers
   reference/mcp
