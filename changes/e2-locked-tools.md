- Install Cedar, oasdiff and Vacuum with `stringline install-tools`. Each
  release archive is verified against its SHA-256 pin before any binary is installed.
- Stringline, the datacontract CLI and the Ossie validator use fully version-pinned
  Python dependencies. New estates pin the PyPI release in `requirements-stringline.txt`.
  When copying the updated Makefile into an existing estate, copy that file too.
