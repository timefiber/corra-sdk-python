"""``python -m corra``: the ``corra`` command."""
import sys

from .cli.main import main

sys.exit(main())
