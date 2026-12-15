#!/usr/bin/env python3
"""
Generate dbt properties files from a LinkML schema.

One run writes two files describing the same warehouse tables, columns and
tests, for the two kinds of dbt project that use them:

  <schema stem>_sources.yml   `sources:` -- for projects that READ the
                              warehouse, e.g. FHIR transforms:
                              {{ source('cam', 'study') }}
  <schema stem>_models.yml    `models:` -- for the project that BUILDS the
                              warehouse tables: one model per table, with an
                              enforced contract (column names and
                              `data_type`s), so `dbt build` fails when a
                              model drifts from the LinkML model.

They differ only in the wrapper, the contract, and relationships tests
pointing at `source('cam', ...)` vs `ref(...)`. Every column carries a
`data_type` (text, integer, double precision, ...: names PostgreSQL and
DuckDB share). Tests are written under `data_tests:` (dbt >= 1.8).

IMPORTANT: this script generates dbt properties that describe the *relational*
(SQL) form of the schema, not the raw LinkML class/slot structure. LinkML's
SQL DDL generator (`gen-sqltables` / `SQLTableGenerator`) does not map
classes to tables directly -- it first runs the schema through
`linkml.transformers.relmodel_transformer.RelationalModelTransformer`, which:

  - extracts every multivalued slot (whether its range is a literal type,
    an enum, or a class) into its own linking table, e.g. a 0..* slot
    `external_id` on class `Study` becomes a table `study_external_id`
    with a backref FK column `study_study_id` and a value column
    `external_id`
  - adds backref/foreign-key columns for single-valued class-range slots
  - marks generated PK/FK/backref columns with `primary_key`,
    `foreign_key`, and `backref` annotations

This script runs that same transformer before generating dbt sources, so
the tables/columns it describes -- and the tests it infers -- match what
the SQL DDL generator will actually produce, including linking tables you
did not write by hand in the LinkML schema itself.

Names follow the dbt-built warehouse rather than the DDL: every table and
column is the SQL generator's name with case dropped and underscores kept
(`car_utils.warehouse_name`), e.g. table `ActivityDefinition_external_id`
-> `activitydefinition_external_id`, column
`ActivityDefinition_activity_definition_id` ->
`activitydefinition_activity_definition_id`. All-lowercase names need no
quoting and behave the same in PostgreSQL and DuckDB. Abstract and mixin
classes get no table, and neither do the linking tables generated for their
multivalued slots (e.g. `Record_external_id`).

The source has a stable name (`cam` by default), so models always write
`{{ source('cam', 'study') }}`, and a schema taken from a dbt var
(`cam_schema`, default `dev_include_access`), so each deployment sets its
schema without regenerating this file.

Requires the full `linkml` package (not just `linkml_runtime`), since that's
where RelationalModelTransformer lives. If your project already uses LinkML's
SQL generator, you already have this dependency.

Inferred dbt tests, per column:
  - `not_null`         for slots marked `required: true`, and any column
                        that's part of a table's primary key (including
                        composite keys on generated linking tables)
  - `unique`            for a single-column (non-composite) primary key
  - `accepted_values`   for slots whose range is a LinkML enum
  - `relationships`     for any column the transformer marked with a
                        `foreign_key` annotation (covers both ordinary FK
                        slots and the backref columns on linking tables)
  - `uri_or_curie_format` / `valid_uri_format`
                        for slots whose range resolves (following the
                        LinkML type's `typeof` chain, so custom subtypes
                        count too) to the built-in `uriorcurie` or `uri`
                        types. These are custom generic tests -- see the
                        companion `uri_curie_tests.sql` macro file, which
                        must be added to your dbt project's macros/
                        directory (e.g. tests/generic/) for these tests
                        to resolve.

Slots whose acceptable values are described via a multi-member `any_of`
(instead of, or in addition to, a plain `range`) are handled specially --
see `build_any_of_test()` for the full logic. In short:

  - `any_of` members that are ALL enums (e.g. `EnumSubjectType` +
    `EnumUnknownOther`) produce a single `accepted_values` test built from
    the union of every listed enum's permissible values.
  - `any_of` members that mix a base semantic type (`Concept` or
    `uriorcurie`) with one or more enums (e.g. `Concept` +
    `EnumStudyDesign`) produce only a format test for the base type
    (`curie_format` for `Concept`, `uri_or_curie_format` for `uriorcurie`).
    The enum member is treated as a recommended/example value set, not a
    closed one, so it is intentionally NOT turned into an `accepted_values`
    test -- doing so would reject valid values outside the enum.
  - `any_of` members that are neither enums nor a recognized base type
    (e.g. site-specific ID types like `obGlobalID` / `deGlobalID` /
    `msGlobalID` that only share an `xx-{nanoid}` naming convention)
    produce a lenient `accepted_id_prefix` test checking that the value
    starts with one of the expected two-letter prefixes. `curie_format`
    and `accepted_id_prefix` are custom generic tests and, like
    `uri_or_curie_format` / `valid_uri_format`, must be defined in your
    dbt project's macros/ directory for these tests to resolve.

And per table:
  - a `dbt_utils.unique_combination_of_columns` test for composite primary
    keys (e.g. on linking tables) and for any LinkML `unique_keys` spanning
    more than one slot. This requires the `dbt_utils` package in your dbt
    project; pass --no-composite-key-tests to omit these if you don't have
    it installed.

Intended to be run as part of a LinkML project's GitHub release action, e.g.:

    gen-dbtmodel \\
        --schema src/mymodel/schema/mymodel.yaml \\
        --output-dir project/dbt

If --schema is omitted, the script falls back to auto-detecting
src/*/schema/*.yaml, matching the original script's behavior. Files go to
--output-dir (default project/dbt).
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from car_utils import warehouse_name
from linkml.transformers.relmodel_transformer import RelationalModelTransformer
from linkml_runtime.linkml_model.meta import ClassDefinition, SlotDefinition
from linkml_runtime.utils.schemaview import SchemaView

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


DEFAULT_SOURCE_NAME = "cam"
DEFAULT_SOURCE_SCHEMA = "{{ var('cam_schema', 'dev_include_access') }}"


def annotation_value(slot: SlotDefinition, tag: str) -> str | None:
    """Safely fetch a slot annotation value by tag, or None if absent.

    linkml_runtime's Annotations container doesn't always support a plain
    dict-style .items()/.get() across versions, but `in` and `[]` are
    reliable, so we use those instead.
    """
    if not slot.annotations or tag not in slot.annotations:
        return None
    return slot.annotations[tag].value


def is_primary_key_slot(slot: SlotDefinition) -> bool:
    """A slot is a PK column if LinkML marks it identifier/key, or if the
    relational transformer auto-generated it as part of a linking table's
    primary key (marked via the `primary_key` annotation)."""
    if slot.identifier or slot.key:
        return True
    return str(annotation_value(slot, "primary_key")).lower() == "true"


def resolve_type_root(range_name: str | None, view: SchemaView) -> str | None:
    """Walk a LinkML type's `typeof` chain up to its ultimate base type.

    Schemas often define custom types like `IdentifierType: typeof:
    uriorcurie` rather than using the bare `uriorcurie`/`uri` type names
    directly, so a plain string comparison against `slot.range` isn't
    enough -- we need to follow the chain to see what the type ultimately
    derives from. Returns None if `range_name` isn't a type at all (e.g.
    it's a class or enum reference).
    """
    all_types = view.all_types()
    current = range_name
    visited: set[str] = set()
    while current in all_types and current not in visited:
        visited.add(current)
        typeof = all_types[current].typeof
        if not typeof:
            break
        current = str(typeof)
    return current if current in visited else None


def classify_any_of_range(range_name: str, view: SchemaView) -> str:
    """Classify a single `any_of` member's range into a coarse bucket that
    determines how the group as a whole should be tested.

    Returns one of: "enum", "uriorcurie", "uri", "concept", "other".
    """
    if range_name in view.all_enums():
        return "enum"
    type_root = resolve_type_root(range_name, view)
    if type_root == "uriorcurie":
        return "uriorcurie"
    if type_root == "uri":
        return "uri"
    if range_name == "Concept":
        return "concept"
    return "other"


def build_any_of_test(slot: SlotDefinition, view: SchemaView) -> Any | None:
    """Build the single dbt test appropriate for a slot whose acceptable
    values are defined via `any_of` rather than (or in addition to) a plain
    `range`. Returns None if the slot has no `any_of` to consider.

    Three shapes are supported, matched in priority order:

    1. One or more members resolve to a "base" semantic type -- currently
       `Concept` or `uriorcurie` (and, for completeness, the related `uri`
       type). Any other members are enums that document a recommended or
       example set of values, e.g.:

           any_of:
             - range: Concept
             - range: EnumStudyDesign

       Because the enum is advisory only, the value just needs to be a
       syntactically valid Concept/URI/CURIE -- it does NOT need to appear
       in the enum. So we emit only the base type's format test and
       deliberately ignore the enum member(s); adding an `accepted_values`
       test here would incorrectly reject valid out-of-enum values.

    2. Every member is an enum, with no base-type member present -- the
       acceptable values are the union of all of those enums' permissible
       values, e.g.:

           any_of:
             - range: EnumSubjectType
             - range: EnumUnknownOther

    3. Members are unrecognized (neither an enum nor a known base type) --
       e.g. site-specific ID types that only share a naming convention,
       such as:

           any_of:
             - range: obGlobalID
             - range: deGlobalID
             - range: msGlobalID

       There isn't enough schema information here for a precise test, so
       we fall back to a lenient check that the value starts with one of
       the expected `xx-` prefixes (first two letters of each range name,
       lowercased, per the `xx-{nanoid}` naming convention), via the
       `accepted_id_prefix` custom generic test.
    """
    any_of = getattr(slot, "any_of", None)
    if not any_of:
        return None

    member_ranges = [str(m.range) for m in any_of if getattr(m, "range", None)]
    if not member_ranges:
        return None

    buckets: dict[str, list[str]] = {}
    for r in member_ranges:
        buckets.setdefault(classify_any_of_range(r, view), []).append(r)

    # Case 1: a base semantic type is present -- test its format only, and
    # ignore any enum members (they're recommended/example values, not a
    # closed set).
    for kind, test_name in (
        ("uriorcurie", "uri_or_curie_format"),
        ("uri", "valid_uri_format"),
        ("concept", "curie_format"),
    ):
        if kind in buckets:
            return test_name

    # Case 2: every member is an enum -> union of permissible values.
    if buckets.get("enum") and not buckets.get("other"):
        values: list[str] = []
        seen: set[str] = set()
        for enum_name in buckets["enum"]:
            enum_def = view.get_enum(enum_name)
            for v in enum_def.permissible_values.keys():
                if v not in seen:
                    seen.add(v)
                    values.append(v)
        if values:
            return {"accepted_values": {"arguments": {"values": values}}}
        return None

    # Case 3: unrecognized types with no enum/format info to test against.
    if buckets.get("other"):
        prefixes = sorted({name[:2].lower() + "-" for name in buckets["other"]})
        return {"accepted_id_prefix": {"arguments": {"prefixes": prefixes}}}

    return None


def build_column_tests(
    slot: SlotDefinition,
    pk_names: list[str],
    view: SchemaView,
    class_to_table: dict[str, str],
    relationship_to: Callable[[str], str],
) -> list[Any]:
    """Infer a list of dbt column tests for a single transformed-schema attribute.

    `relationship_to(table)` renders a relationships test's `to:`, e.g.
    `source('cam', 'study')` or `ref('study')`."""
    tests: list[Any] = []
    is_pk = slot.name in pk_names
    is_composite_pk = len(pk_names) > 1

    if slot.required or is_pk:
        tests.append("not_null")

    if is_pk and not is_composite_pk and not slot.multivalued:
        tests.append("unique")

    # Multivalued attributes shouldn't normally survive the relational
    # transform (they get extracted into their own linking tables), but
    # guard anyway in case a future transformer version leaves one inlined.
    if slot.multivalued:
        return tests

    # any_of: some slots define their acceptable values via a multi-member
    # `any_of` list instead of (or in addition to) a plain `range` -- e.g.
    # `range: Concept` paired with `any_of: [Concept, EnumStudyDesign]`, or
    # an any_of made up entirely of enums. See build_any_of_test() for the
    # three shapes this covers. When present, this takes priority over the
    # plain-range format/enum tests below, since it's the more specific
    # description of what values are actually acceptable.
    any_of_test = build_any_of_test(slot, view)
    if any_of_test is not None:
        tests.append(any_of_test)
    else:
        # uriorcurie / uri: LinkML's URI-ish types don't map to a SQL
        # constraint on their own, so add a custom generic test (see
        # `uri_or_curie_format` / `valid_uri_format` in the companion
        # macros this script emits) that checks the value's lexical form
        # against the URI/CURIE grammar. Resolve through the type's
        # `typeof` chain so custom subtypes (e.g. `IdentifierType: typeof:
        # uriorcurie`) are caught too, not just the bare `uriorcurie`/`uri`
        # type names.
        type_root = resolve_type_root(str(slot.range) if slot.range else None, view)
        if type_root == "uriorcurie":
            tests.append("uri_or_curie_format")
        elif type_root == "uri":
            tests.append("valid_uri_format")

    # relationships (foreign key): prefer the transformer's own
    # `foreign_key` annotation, which it sets on every FK/backref column
    # it generates (both ordinary FK slots and linking-table backrefs).
    #
    # Skipped entirely when `any_of` produced a test above: a slot like
    # `range: Concept` + `any_of: [EnumSubjectType, EnumUnknownOther]` has
    # a class range (Concept), so this block would otherwise treat it as a
    # straight FK into the concept table -- but any_of means the actual
    # acceptable values are the enum-derived set (or, for base-type cases,
    # any syntactically valid Concept/CURIE), not "any row in Concept".
    if any_of_test is None:
        fk_target = annotation_value(slot, "foreign_key")
        if fk_target and "." in fk_target:
            target_class, target_slot_name = fk_target.split(".", 1)
            target_table = class_to_table.get(target_class)
            if target_table:
                tests.append(
                    {
                        "relationships": {
                            "arguments": {
                                "to": relationship_to(target_table),
                                "field": warehouse_name(target_slot_name),
                                "column_name": warehouse_name(slot.name),
                            }
                        }
                    }
                )
        elif slot.range and slot.range in view.all_classes():
            # Fallback for schemas/LinkML versions where the annotation isn't
            # present but the range is still clearly a class reference.
            target_id_slot = view.get_identifier_slot(slot.range)
            target_table = class_to_table.get(slot.range)
            if target_id_slot and target_table:
                tests.append(
                    {
                        "relationships": {
                            "arguments": {
                                "to": relationship_to(target_table),
                                "field": warehouse_name(target_id_slot.name),
                                "column_name": warehouse_name(slot.name),
                            }
                        }
                    }
                )
        elif slot.range and slot.range in view.all_enums():
            # accepted_values: range is an enum with a fixed permissible_values set.
            enum_def = view.get_enum(slot.range)
            values = list(enum_def.permissible_values.keys())
            if values:
                tests.append({"accepted_values": {"arguments": {"values": values}}})

    return tests


def build_table_tests(
    class_def: ClassDefinition,
    pk_names: list[str],
    composite_key_tests: bool,
) -> list[Any]:
    """Table-level tests: composite PK uniqueness, and any multi-slot
    LinkML unique_keys not already covered by the PK."""
    if not composite_key_tests:
        return []

    table_tests: list[Any] = []

    if len(pk_names) > 1:
        table_tests.append(
            {
                "dbt_utils.unique_combination_of_columns": {
                    "arguments": {
                        "combination_of_columns": [warehouse_name(x) for x in pk_names]
                    }
                }
            }
        )

    for uk in (class_def.unique_keys or {}).values():
        uk_slots = list(uk.unique_key_slots)
        if set(uk_slots) == set(pk_names):
            continue  # already covered by the PK test above
        if len(uk_slots) > 1:
            table_tests.append(
                {
                    "dbt_utils.unique_combination_of_columns": {
                        "arguments": {
                            "combination_of_columns": [
                                warehouse_name(str(s)) for s in uk_slots
                            ]
                        }
                    }
                }
            )

    return table_tests


def apply_single_slot_unique_keys(
    class_def: ClassDefinition, pk_names: list[str], columns: list[dict[str, Any]]
) -> int:
    """LinkML unique_keys spanning exactly one slot map to a plain column-level
    `unique` test rather than a table-level combination test. Returns the
    number of tests added."""
    added = 0
    columns_by_name = {c["name"]: c for c in columns}
    for uk in (class_def.unique_keys or {}).values():
        uk_slots = list(uk.unique_key_slots)
        if set(uk_slots) == set(pk_names):
            continue  # already unique via the PK
        if len(uk_slots) == 1:
            col = columns_by_name.get(warehouse_name(str(uk_slots[0])))
            if col is not None and "unique" not in col.get("data_tests", []):
                col.setdefault("data_tests", []).append("unique")
                added += 1
    return added


# LinkML type (after following `typeof`) -> SQL type for a column's
# `data_type`. These names mean the same in PostgreSQL and DuckDB. Anything
# else (string, uri, uriorcurie, custom ID types, enums) is text.
SQL_TYPES = {
    "integer": "integer",
    "float": "double precision",
    "double": "double precision",
    "decimal": "numeric",
    "boolean": "boolean",
    "date": "date",
    "datetime": "timestamp",
    "time": "time",
}


def column_data_type(slot: SlotDefinition, view: SchemaView) -> str:
    """SQL type of a transformed-schema column. A column whose range is a
    class is a foreign key and takes the type of that class's identifier."""
    range_name = str(slot.range) if slot.range else None
    if range_name in view.all_classes():
        id_slot = view.get_identifier_slot(range_name)
        if id_slot is None:
            id_slot = next(
                (
                    s
                    for s in view.class_induced_slots(range_name)
                    if is_primary_key_slot(s)
                ),
                None,
            )
        range_name = (
            str(id_slot.range) if id_slot is not None and id_slot.range else None
        )
    root = resolve_type_root(range_name, view) or range_name
    return SQL_TYPES.get(str(root), "text")


def relational_view(linkml_schema_path: str) -> tuple[SchemaView, SchemaView]:
    """(original view, relational view). The relational view comes from the
    same transform LinkML's SQL DDL generator uses, so it describes the
    actual tables -- including linking tables for multivalued slots that
    don't exist as classes anywhere in the LinkML schema itself."""
    original_view = SchemaView(linkml_schema_path)
    rel_schema = RelationalModelTransformer(original_view).transform().schema
    return original_view, SchemaView(rel_schema)


def build_tables(
    original_view: SchemaView,
    view: SchemaView,
    relationship_to: Callable[[str], str],
    include_abstract: bool = False,
    composite_key_tests: bool = True,
) -> list[dict[str, Any]]:
    """One dbt properties entry per warehouse table: name, description,
    columns (with `data_type` and `data_tests`) and table-level tests. The
    same entries serve as source tables and as models."""
    all_classes: dict[str, ClassDefinition] = view.schema.classes

    # Abstract/mixin classes have no table, and neither do the linking tables
    # the transformer generates for their multivalued slots (it marks those
    # concrete, e.g. Record_external_id for abstract Record). A linking table
    # names its owner as the range of its backref column.
    abstract = {
        cname
        for cname, cdef in original_view.all_classes().items()
        if cdef.mixin or cdef.abstract
    }

    def owner(cdef: ClassDefinition) -> str | None:
        for attr in cdef.attributes.values():
            if annotation_value(attr, "backref") == "true":
                return str(attr.range)
        return None

    concrete_classes = {
        cname: cdef
        for cname, cdef in all_classes.items()
        if include_abstract
        or not (cdef.mixin or cdef.abstract or owner(cdef) in abstract)
    }
    class_to_table = {cname: warehouse_name(cname) for cname in concrete_classes}

    tables: list[dict[str, Any]] = []
    for class_name, class_def in concrete_classes.items():
        attrs: dict[str, SlotDefinition] = class_def.attributes
        pk_names = [str(sn) for sn, s in attrs.items() if is_primary_key_slot(s)]

        description = str(class_def.description) if class_def.description else None
        if description is None:
            backref = next(
                (s for s in attrs.values() if annotation_value(s, "backref") == "true"),
                None,
            )
            if backref is not None:
                description = (
                    f"Linking table generated for a multivalued slot on "
                    f"{backref.range}."
                )
            else:
                description = f"Table for {class_name}"

        columns: list[dict[str, Any]] = []
        for slot_name, slot in attrs.items():
            column_info: dict[str, Any] = {
                "name": warehouse_name(str(slot_name)),
                "description": str(slot.description) if slot.description else "",
                "data_type": column_data_type(slot, view),
            }
            tests = build_column_tests(
                slot, pk_names, view, class_to_table, relationship_to
            )
            if tests:
                column_info["data_tests"] = tests
            columns.append(column_info)

        apply_single_slot_unique_keys(class_def, pk_names, columns)

        table_info: dict[str, Any] = {
            "name": class_to_table[class_name],
            "description": description,
            "columns": columns,
        }
        table_tests = build_table_tests(class_def, pk_names, composite_key_tests)
        if table_tests:
            table_info["data_tests"] = table_tests
        tables.append(table_info)

    return tables


def count_tests(tables: list[dict[str, Any]]) -> int:
    return sum(
        len(t.get("data_tests", []))
        + sum(len(c.get("data_tests", [])) for c in t["columns"])
        for t in tables
    )


def generate_dbt_sources(
    linkml_schema_path: str,
    source_name: str = DEFAULT_SOURCE_NAME,
    source_schema: str | None = DEFAULT_SOURCE_SCHEMA,
    source_description: str = "Database schema containing access policy data.",
    include_abstract: bool = False,
    composite_key_tests: bool = True,
    views: tuple[SchemaView, SchemaView] | None = None,
) -> dict[str, Any]:
    """dbt sources file: for projects that read the warehouse tables
    (`{{ source('cam', 'study') }}`)."""
    original_view, view = views or relational_view(linkml_schema_path)
    tables = build_tables(
        original_view,
        view,
        lambda table: f"source('{source_name}', '{table}')",
        include_abstract,
        composite_key_tests,
    )
    logger.info(
        "Sources: %d tables, %d tests from %s",
        len(tables),
        count_tests(tables),
        linkml_schema_path,
    )
    source: dict[str, Any] = {"name": source_name, "description": source_description}
    if source_schema:
        source["schema"] = source_schema
    source["tables"] = tables
    return {"version": 2, "sources": [source]}


def generate_dbt_models(
    linkml_schema_path: str,
    include_abstract: bool = False,
    composite_key_tests: bool = True,
    views: tuple[SchemaView, SchemaView] | None = None,
) -> dict[str, Any]:
    """dbt models properties file: for the project that builds the warehouse
    tables. One model per table, named as the table, with an enforced
    contract, so `dbt build` fails if a model's columns or column types
    drift from the LinkML model."""
    original_view, view = views or relational_view(linkml_schema_path)
    tables = build_tables(
        original_view,
        view,
        lambda table: f"ref('{table}')",
        include_abstract,
        composite_key_tests,
    )
    logger.info(
        "Models: %d tables, %d tests from %s",
        len(tables),
        count_tests(tables),
        linkml_schema_path,
    )
    models = []
    for table in tables:
        model = {k: table[k] for k in ("name", "description")}
        model["config"] = {"contract": {"enforced": True}}
        model["columns"] = table["columns"]
        if "data_tests" in table:
            model["data_tests"] = table["data_tests"]
        models.append(model)
    return {"version": 2, "models": models}


def resolve_default_schema_path() -> Path:
    """Auto-detect src/*/schema/*.yaml, matching the original script's behavior."""
    schema_dirs = list(Path(".").glob("src/*/schema"))
    if not schema_dirs:
        raise FileNotFoundError(
            "Could not auto-detect a LinkML schema under src/*/schema/. "
            "Pass --schema explicitly."
        )
    model_name = schema_dirs[0].parent.stem
    return Path(f"src/{model_name}/schema/{model_name}.yaml")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--schema",
        type=Path,
        default=None,
        help="Path to the LinkML schema YAML. Auto-detected from "
        "src/*/schema/*.yaml if omitted.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("project/dbt"),
        help="Directory to write <schema stem>_sources.yml and "
        "<schema stem>_models.yml into. Default: %(default)s.",
    )
    parser.add_argument(
        "--source-name",
        default=DEFAULT_SOURCE_NAME,
        help="dbt source name models refer to, as in source('<name>', ...). "
        "Default: %(default)s.",
    )
    parser.add_argument(
        "--source-schema",
        default=DEFAULT_SOURCE_SCHEMA,
        help="Schema the source tables live in; may be Jinja. Pass an empty "
        "string to omit it (dbt then uses the source name). "
        "Default: %(default)s.",
    )
    parser.add_argument(
        "--source-description",
        default="Database schema containing access policy data.",
        help="dbt source description to use in the generated file.",
    )
    parser.add_argument(
        "--include-abstract-tables",
        action="store_true",
        help="Include LinkML abstract/mixin classes as dbt source tables. "
        "Off by default, matching the assumption that abstract/mixin "
        "classes aren't real database tables.",
    )
    parser.add_argument(
        "--no-composite-key-tests",
        dest="composite_key_tests",
        action="store_false",
        help="Omit dbt_utils.unique_combination_of_columns tests for "
        "composite primary keys and multi-slot unique_keys. Use this if "
        "your dbt project doesn't have the dbt_utils package installed.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        schema_path = args.schema or resolve_default_schema_path()
        if not schema_path.exists():
            raise FileNotFoundError(f"LinkML schema not found: {schema_path}")

        views = relational_view(str(schema_path))
        outputs = {
            "sources": generate_dbt_sources(
                str(schema_path),
                source_name=args.source_name,
                source_schema=args.source_schema or None,
                source_description=args.source_description,
                include_abstract=args.include_abstract_tables,
                composite_key_tests=args.composite_key_tests,
                views=views,
            ),
            "models": generate_dbt_models(
                str(schema_path),
                include_abstract=args.include_abstract_tables,
                composite_key_tests=args.composite_key_tests,
                views=views,
            ),
        }

        args.output_dir.mkdir(exist_ok=True, parents=True)
        for kind, config_dict in outputs.items():
            output = args.output_dir / f"{schema_path.stem}_{kind}.yml"
            with output.open("w") as f:
                # sort_keys=False preserves the version -> sources hierarchy
                yaml.dump(
                    config_dict, f, sort_keys=False, default_flow_style=False, width=512
                )
            logger.info("Wrote dbt %s file %s", kind, output)
        return 0

    except Exception as exc:  # noqa: BLE001 - surface any failure clearly to CI
        logger.error("Failed to generate dbt files: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
