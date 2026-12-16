"""Write one reST page per service client and its types (run by `make html`)."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from corra.model import available_services, load_service_model  # noqa: E402


def main() -> None:
    out = HERE / "reference" / "services"
    out.mkdir(parents=True, exist_ok=True)
    index = ["Clients", "=======", "", "One client per Corra product. Every method is generated from the product's "
             "public API contract.", "", ".. toctree::", "   :maxdepth: 1", ""]
    for service in available_services():
        model = load_service_model(service)
        cls = model.metadata["class_name"] + "Client"
        title = f"{model.product_name}: ``corra.client(\"{service}\")``"
        planned = sum(op.planned for op in model.operations())
        note = ""
        if planned:
            note = (f".. note::\n\n   {planned} of the {len(model.operations())} operations are *planned*: not yet "
                    "available to access keys. See :class:`~corra.exceptions.OperationNotAvailableError`.\n")
        waiters = "\n".join(f"- ``{n}``: {w.get('description', '')}" for n, w in sorted(model.waiters.items()))
        pags = ", ".join(f"``{n}``" for n in sorted(model.paginators))
        (out / f"{service}.rst").write_text(
            f"{title}\n{'=' * len(title)}\n\n{note}\n"
            f"API version ``{model.api_version}``. Endpoint ``{model.metadata['endpoint_template']}``.\n\n"
            f"**Paginators:** {pags or 'none'}\n\n**Waiters:**\n\n{waiters or 'none'}\n\n"
            f".. autoclass:: corra.services.{service}.client.{cls}\n   :members:\n   :inherited-members:\n"
            f"   :exclude-members: _make_api_call\n\n"
            f"Response types\n--------------\n\n.. automodule:: corra.services.{service}.types\n   :members:\n"
            f"   :undoc-members:\n   :show-inheritance:\n   :exclude-members: SHAPE_CLASSES\n",
            encoding="utf-8")
        index.append(f"   {service}")
    (out / "index.rst").write_text("\n".join(index) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
