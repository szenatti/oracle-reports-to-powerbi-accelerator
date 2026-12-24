# Third-party notices

The project does not copy or vendor third-party source code. Runtime and
development dependencies are installed by the package manager and retain their
own licences:

| Dependency | Use | Licence |
|---|---|---|
| jsonschema, with attrs, jsonschema-specifications, referencing and rpds-py | Validation of generated Power BI projects against Microsoft's JSON schemas | MIT |
| Pydantic | Typed validation and JSON Schema generation | MIT |
| PyYAML | Safe YAML parsing | MIT |
| lxml | XML parsing, RDL generation and schema checks | BSD-3-Clause |
| SQLGlot | Oracle SQL parsing | MIT |
| Typer | Command-line interface | MIT |
| Hatchling | Package build backend | MIT |
| mypy | Static type checking | MIT |
| pytest | Test runner | MIT |
| Ruff | Linting and formatting checks | MIT |
| types-PyYAML | Static type information for PyYAML | Apache-2.0 |

`scripts/setup/fetch_rdl_schema.py` and `scripts/setup/fetch_pbir_schemas.py`
download Microsoft's RDL schema and Power BI project JSON schemas into the
ignored `.ora2pbi/` folder for local checks; they are not included in or
redistributed with this repository.

This project adapts repository conventions from
[`szenatti/oracle-to-tsql`](https://github.com/szenatti/oracle-to-tsql); no
source code from that repository is included. The OFR2SSRS attribution
requirement applies if its code is introduced later.
