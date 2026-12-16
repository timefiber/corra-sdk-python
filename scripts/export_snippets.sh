#!/bin/sh
# Copy the tested developer-guide examples (docs/snippets/, run by tests/test_doc_snippets.py)
# into a tf-corra-docs checkout:  scripts/export_snippets.sh /path/to/tf-corra-docs
# They keep their Jinja placeholders ({{ cfg.default_region }}); the docs build fills them in.
set -eu
docs="${1:?usage: scripts/export_snippets.sh <tf-corra-docs checkout>}"
here="$(cd "$(dirname "$0")/.." && pwd)"
target="$docs/content/snippets/python"
[ -d "$target" ] || { echo "no $target (is $docs a tf-corra-docs checkout?)" >&2; exit 2; }
for f in "$here"/docs/snippets/*.py "$here"/docs/snippets/*.sh; do
  cp "$f" "$target/$(basename "$f")"
done
echo "copied $(ls "$here"/docs/snippets | wc -l | tr -d ' ') snippets to $target"
