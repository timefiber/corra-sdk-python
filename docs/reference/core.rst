Sessions, clients and configuration
===================================

.. autofunction:: corra.client

.. autofunction:: corra.setup_default_session

.. autoclass:: corra.Session
   :members: client, get_credentials, get_available_services, available_profiles, region_name, profile_settings

.. autoclass:: corra.config.Config
   :members: merge

.. automodule:: corra.config
   :no-members:

.. autoclass:: corra.credentials.Credentials
   :members: access_key_id, secret_access_key, method

.. automodule:: corra.credentials
   :no-members:

.. automodule:: corra.auth
   :no-members:

.. automodule:: corra.endpoints
   :no-members:

.. autoclass:: corra.baseclient.BaseClient
   :members: close, can_paginate, get_paginator, get_waiter, waiter_names

.. autoclass:: corra.baseclient.ClientMeta
   :members:
